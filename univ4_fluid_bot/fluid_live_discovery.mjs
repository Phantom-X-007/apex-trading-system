import { functionSelector, keccak256Hex } from "../keepers_evm/evm_live_signer.mjs";
import {
  MULTICALL3_ADDRESS, ZERO_ADDRESS, assertReadOnlyRpcMethod, decodeAddressAt, decodeInt256At, decodeUint256At,
  encodeCall, hexToBigInt, normalizeAddress, normalizeBytes32, padAddress, padBool, padBytes32, padInt256, padUint256,
  toStrictBigInt,
} from "./rpc_safety.mjs";
import { decodeUniV4Slot0, STATE_VIEW_GET_LIQUIDITY_SELECTOR, STATE_VIEW_GET_SLOT0_SELECTOR } from "./univ4_scanner.mjs";

// Fluid's published deployments/{mainnet,arbitrum,base} and Uniswap v4's deployment registry.
const DEX_RESOLVER = "0x05bd8269a20c472b148246de20e6852091bf16ff";
export const FLUID_VAULT_REGISTRY = Object.freeze({
  1: Object.freeze({
    resolver: "0x6943ed9e53e3713bf24a92016984254311772f1a",
    vaults: Object.freeze(["0x0c8c77b7ff4c2af7f6cebbe67350a490e3dd6cb3", "0x1982cc7b1570c2503282d0a0b41f69b3b28fdcc3", "0x6f72895cf6904489bcd862c941c3d02a3e4f03e"]),
    manager: "0x000000000004444c5dc75cb358380d2e3de08a90",
    view: "0x7ffe42c4a5deea5b0fec41c94c136cf115597227",
  }),
  42161: Object.freeze({
    resolver: "0xa5c3e16523eeeddcc34706b0e6be88b4c6ea95cc",
    vaults: Object.freeze(["0xeabbfca72f8a8bf14c4ac59e69ecb2eb69f0811c", "0xa0f83fc5885cebc0420ce7c7b139adc80c4f4d91", "0xe16a6f5359abb1f61ce71e25dd0932e3e00b00eb"]),
    manager: "0x360e68faccca8ca495c1b759fd9eee466db9fb32",
    view: "0x76fd297e2d437cd7f76d50f01afe6160f86e9990",
  }),
  8453: Object.freeze({
    resolver: "0xa5c3e16523eeeddcc34706b0e6be88b4c6ea95cc",
    vaults: Object.freeze(["0xeabbfca72f8a8bf14c4ac59e69ecb2eb69f0811c", "0xbec491fef7b4f666b270f9d5e5c3f443cbf20991", "0x4045720a33193b4fe66c94dfbc8d37b0b4d9b469"]),
    manager: "0x498581ff718922c3f8e6a244956af099b2652b2b",
    view: "0xa3c0c9b65bad0b08107aa264b0f3db444b867a71",
  }),
});

const SEL = Object.fromEntries(Object.entries({
  liquidation: "getVaultLiquidation(address,uint256)", state: "getVaultState(address)",
  vaultConfig: "getVaultVariables2Raw(address)", fluidReserves: "getPoolReservesAdjusted(address)",
  fluidSwap: "estimateSwapIn(address,bool,uint256,uint256)", decimals: "decimals()", manager: "poolManager()",
  balance: "balanceOf(address)", nativeBalance: "getEthBalance(address)", premium: "FLASHLOAN_PREMIUM_TOTAL()",
  aaveConfig: "getConfiguration(address)", aaveReserve: "getReserveData(address)",
  balancerCollector: "getProtocolFeesCollector()", balancerFee: "getFlashLoanFeePercentage()",
}).map(([k, signature]) => [k, functionSelector(signature)]));

const PPM = 1_000_000n;
const Q192 = 1n << 192n;
const MAX_SIZE = (1n << 127n) - 1n;
const NATIVE_FLUID = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee";
const configInt = (v, label, min, max) => toStrictBigInt(v, label, { min, max });
const address = (value) => {
  const addr = normalizeAddress(value);
  if (addr === ZERO_ADDRESS) throw new RangeError("contract address must be nonzero");
  return addr;
};
const currency = (value) => normalizeAddress(value) === NATIVE_FLUID ? ZERO_ADDRESS : normalizeAddress(value);
const request = (target, selector, ...words) => ({ target, callData: encodeCall(selector, ...words), allowFailure: true });
const getData = (row) => {
  if (!row?.success) throw new Error("READ_FAILED");
  return row.returnData;
};
const byKey = (a, b) => a.id < b.id ? -1 : a.id > b.id ? 1 : 0;

function bounded(entries, label, limit) {
  if (!Array.isArray(entries) || entries.length > limit) throw new RangeError(`${label} must contain at most ${limit} entries`);
  return entries;
}

function uniqueRows(rows) {
  return [...new Map(rows.map((row) => [row.id, row])).values()].sort(byKey);
}

function poolKey(row) {
  const token0 = normalizeAddress(row.currency0);
  const token1 = normalizeAddress(row.currency1);
  const hooks = normalizeAddress(row.hooks ?? ZERO_ADDRESS);
  const fee = configInt(row.fee, "PoolKey.fee", 0n, PPM - 1n);
  const spacing = configInt(row.tickSpacing, "PoolKey.tickSpacing", 1n, 32_767n);
  if (token0 >= token1 || hooks !== ZERO_ADDRESS) throw new RangeError("discovery needs an ordered, hookless V4 PoolKey");
  const id = keccak256Hex(Buffer.from(
    padAddress(token0) + padAddress(token1) + padUint256(fee) + padInt256(spacing) + padAddress(hooks), "hex",
  ));
  return { id, token0, token1, fee, spacing };
}

function parseConfig(config) {
  const chainId = Number(configInt(config.chainId ?? 1, "chainId", 1n, 2n ** 32n - 1n));
  if (!Object.hasOwn(FLUID_VAULT_REGISTRY, chainId)) throw new RangeError("unregistered Fluid discovery chain");
  const defaults = FLUID_VAULT_REGISTRY[chainId];
  const vaults = [...new Set(bounded(config.vaults ?? defaults.vaults, "vaults", 64).map(address))].sort();
  const v4Pools = uniqueRows(bounded(config.v4Pools ?? [], "v4Pools", 16).map(poolKey));
  const fluidPools = [...new Set(bounded(config.fluidPools ?? [], "fluidPools", 16).map(address))].sort();
  bounded([...v4Pools, ...fluidPools], "combined pools", 16);
  const manager = address(config.poolManager ?? defaults.manager);
  const sources = uniqueRows(bounded(config.flashSources ?? [], "flashSources", 16).map((row) => {
    const kind = row.kind;
    if (!["UNIV4", "MORPHO", "BALANCER", "AAVE"].includes(kind)) throw new RangeError("invalid flash source kind");
    const provider = address(row.provider ?? (kind === "UNIV4" ? manager : null));
    const token = currency(row.token);
    if ((kind === "UNIV4" && provider !== manager) || (kind !== "UNIV4" && token === ZERO_ADDRESS)) {
      throw new RangeError("flash source is incompatible with the configured manager or token");
    }
    return {
      kind, token, provider, id: `${kind}:${token}:${provider}`,
      holder: kind === "AAVE" ? address(row.balanceHolder) : provider,
      collector: kind === "BALANCER" ? address(row.feeCollector) : null,
      maxAmount: configInt(row.maxAmount ?? MAX_SIZE, "source maxAmount", 1n, MAX_SIZE),
    };
  }));
  return { chainId, vaults, v4Pools, fluidPools, sources, manager,
    view: address(config.stateView ?? defaults.view),
    vaultResolver: address(config.vaultResolver ?? defaults.resolver),
    dexResolver: address(config.dexReservesResolver ?? DEX_RESOLVER),
    maxHeadAgeMs: configInt(config.maxHeadAgeMs ?? 15_000, "maxHeadAgeMs", 1n, 120_000n) };
}

const vaultProbe = (resolver, vault, amount = 0n) => request(resolver, SEL.liquidation, padAddress(vault), padUint256(amount));

function decodeLiquidation(data, vault) {
  if (decodeAddressAt(data, 0) !== vault) throw new Error("VAULT_MISMATCH");
  return {
    debtToken: currency(decodeAddressAt(data, 1)), collateralToken: currency(decodeAddressAt(data, 2)),
    usesShares: decodeAddressAt(data, 3) !== ZERO_ADDRESS || decodeAddressAt(data, 4) !== ZERO_ADDRESS,
    debtAmt: decodeUint256At(data, 5), colAmt: decodeUint256At(data, 6),
  };
}

function decodeFluidPool(data, pool, resolver) {
  if (decodeAddressAt(data, 0) !== pool || decodeUint256At(data, 4) === 0n) throw new Error("FLUID_POOL_UNAVAILABLE");
  const token0 = currency(decodeAddressAt(data, 1));
  const token1 = currency(decodeAddressAt(data, 2));
  const feePpm = decodeUint256At(data, 3);
  const curves = [5, 11].map((idx) => ({
    real0: decodeUint256At(data, idx), real1: decodeUint256At(data, idx + 1),
    reserve0: decodeUint256At(data, idx + 2), reserve1: decodeUint256At(data, idx + 3),
  })).filter((c) => c.reserve0 > 0n && c.reserve1 > 0n);
  if (token0 === token1 || feePpm >= PPM || curves.length === 0) throw new Error("FLUID_POOL_UNAVAILABLE");
  return { id: pool, venue: "fluid", token0, token1, feePpm, curves, resolver };
}

function directions(pool, scales) {
  return [true, false].map((zeroForOne) => {
    const tokenIn = zeroForOne ? pool.token0 : pool.token1;
    const tokenOut = zeroForOne ? pool.token1 : pool.token0;
    const leg = { ...pool, tokenIn, tokenOut, zeroForOne };
    if (pool.venue === "univ4") {
      const protocol = zeroForOne ? pool.protocolFee & 4095n : pool.protocolFee >> 12n;
      if (protocol > 1000n) throw new Error("INVALID_V4_PROTOCOL_FEE");
      leg.feePpm = protocol + pool.fee - protocol * pool.fee / PPM;
      const squared = pool.sqrtPriceX96 ** 2n;
      leg.rateNum = (zeroForOne ? squared : Q192) * (PPM - leg.feePpm);
      leg.rateDen = (zeroForOne ? Q192 : squared) * PPM;
    } else {
      leg.inputScale = scales.get(tokenIn);
      leg.outputScale = scales.get(tokenOut);
      if (!leg.inputScale || !leg.outputScale) throw new Error("MISSING_TOKEN_DECIMALS");
      leg.curves = pool.curves.map((c) => zeroForOne
        ? { input: c.reserve0, output: c.reserve1, realOutput: c.real1 }
        : { input: c.reserve1, output: c.reserve0, realOutput: c.real0 });
      const best = leg.curves.reduce((a, b) => a.output * b.input >= b.output * a.input ? a : b);
      leg.rateNum = best.output * leg.outputScale * (PPM - pool.feePpm);
      leg.rateDen = best.input * leg.inputScale * PPM;
    }
    return leg;
  });
}

function sourceReads(source) {
  const { token, holder, kind, provider, collector } = source;
  const balance = token === ZERO_ADDRESS
    ? request(MULTICALL3_ADDRESS, SEL.nativeBalance, padAddress(holder)) : request(token, SEL.balance, padAddress(holder));
  if (kind === "AAVE") return [balance, request(provider, SEL.premium),
    request(provider, SEL.aaveConfig, padAddress(token)), request(provider, SEL.aaveReserve, padAddress(token))];
  if (kind === "BALANCER") return [balance, request(provider, SEL.balancerCollector), request(collector, SEL.balancerFee)];
  return [balance];
}

function decodeSource(source, results) {
  const capacity = decodeUint256At(getData(results[0]));
  let feeBps = 0n;
  if (source.kind === "AAVE") {
    feeBps = decodeUint256At(getData(results[1]));
    const flags = decodeUint256At(getData(results[2]));
    const flag = (bit) => (flags >> bit & 1n) === 1n;
    if (feeBps > 10_000n || !flag(56n) || flag(60n) || !flag(63n)
      || decodeAddressAt(getData(results[3]), 8) !== source.holder) throw new Error("AAVE_RESERVE_UNAVAILABLE");
  }
  if (source.kind === "BALANCER" && (decodeAddressAt(getData(results[1])) !== source.collector
    || decodeUint256At(getData(results[2])) !== 0n)) throw new Error("BALANCER_ZERO_FEE_UNAVAILABLE");
  return { ...source, feeBps, capacity: capacity < source.maxAmount ? capacity : source.maxAmount };
}

/** A scan RPC list is same-chain failover. Every subcall is pinned by hash and must see canonical state. */
export async function discoverFluidOpportunities({ rpc, config, nowMs = Date.now() }) {
  const cfg = parseConfig(config);
  const read = (method, params) => {
    assertReadOnlyRpcMethod(method);
    return rpc.call(method, params);
  };
  const [chain, head] = await Promise.all([read("eth_chainId", []), read("eth_getBlockByNumber", ["latest", false])]);
  if (hexToBigInt(chain) !== BigInt(cfg.chainId)) throw new Error("DISCOVERY_CHAIN_MISMATCH");
  const blockNumber = hexToBigInt(head?.number, { maxBits: 64 });
  const timestampMs = hexToBigInt(head?.timestamp, { maxBits: 64 }) * 1000n;
  const baseFeePerGasWei = hexToBigInt(head?.baseFeePerGas, { maxBits: 128 });
  const age = BigInt(nowMs) - timestampMs;
  if (blockNumber === 0n || age < -1000n || age > cfg.maxHeadAgeMs || baseFeePerGasWei === 0n) throw new Error("DISCOVERY_STALE_HEAD");
  const blockHash = normalizeBytes32(head?.hash, "block hash");
  const blockTag = { blockHash, requireCanonical: true };
  const batch = (calls) => {
    assertReadOnlyRpcMethod("eth_call");
    return rpc.multicall3(calls, { blockTag, chunkSize: 12 });
  };
  const jobs = [];
  const failures = [];
  const liquidations = [];
  const pools = [];
  const sources = [];
  function job(id, calls, consume) {
    jobs.push({ id, calls, consume });
  }
  for (const vault of cfg.vaults) {
    job(vault, [vaultProbe(cfg.vaultResolver, vault), request(cfg.vaultResolver, SEL.state, padAddress(vault)),
      request(cfg.vaultResolver, SEL.vaultConfig, padAddress(vault))], (rows) => {
      const quote = decodeLiquidation(getData(rows[0]), vault);
      if (quote.debtAmt === 0n || quote.colAmt === 0n) return;
      const state = getData(rows[1]);
      const liquidationPenaltyBps = decodeUint256At(getData(rows[2])) >> 72n & 1023n;
      liquidations.push({ ...quote, vault, liquidationPenaltyBps, tick: decodeInt256At(state, 1),
        branch: decodeUint256At(state, 2), branchMinTick: decodeInt256At(state, 7),
        opportunityId: `fluid-liq:${cfg.chainId}:${vault}` });
    });
  }
  let managerVerified = false;
  if (cfg.v4Pools.length) job(cfg.view, [request(cfg.view, SEL.manager)], (rows) => {
    managerVerified = decodeAddressAt(getData(rows[0])) === cfg.manager;
    if (!managerVerified) throw new Error("STATE_VIEW_MANAGER_MISMATCH");
  });
  for (const key of cfg.v4Pools) {
    job(key.id, [request(cfg.view, STATE_VIEW_GET_SLOT0_SELECTOR, padBytes32(key.id)),
      request(cfg.view, STATE_VIEW_GET_LIQUIDITY_SELECTOR, padBytes32(key.id))], (rows) => {
      const slot = decodeUniV4Slot0(getData(rows[0]), { poolKeyFee: key.fee });
      const liquidity = decodeUint256At(getData(rows[1]));
      if (!managerVerified || !slot || slot.sqrtPriceX96 === 0n || liquidity === 0n
        || liquidity >= 1n << 128n || slot.lpFee !== key.fee) throw new Error("V4_POOL_UNAVAILABLE");
      pools.push({ ...key, venue: "univ4", manager: cfg.manager, liquidity, ...slot });
    });
  }
  for (const pool of cfg.fluidPools) {
    job(pool, [request(cfg.dexResolver, SEL.fluidReserves, padAddress(pool))], (rows) =>
      pools.push(decodeFluidPool(getData(rows[0]), pool, cfg.dexResolver)));
  }
  for (const source of cfg.sources) {
    job(source.id, sourceReads(source), (rows) => sources.push(decodeSource(source, rows)));
  }
  const results = await batch(jobs.flatMap((j) => j.calls));
  let offset = 0;
  for (const { id, calls, consume } of jobs) {
    try {
      consume(results.slice(offset, offset + calls.length));
    } catch {
      failures.push(id);
    }
    offset += calls.length;
  }

  const tokens = [...new Set(pools.filter((p) => p.venue === "fluid").flatMap((p) => [p.token0, p.token1]))]
    .filter((t) => t !== ZERO_ADDRESS).sort();
  const decimals = await batch(tokens.map((t) => request(t, SEL.decimals)));
  const scales = new Map([[ZERO_ADDRESS, 10n ** 18n]]);
  tokens.forEach((token, i) => {
    try {
      const precision = decodeUint256At(getData(decimals[i]));
      if (precision > 36n) throw new Error("UNSUPPORTED_DECIMALS");
      scales.set(token, 10n ** precision);
    } catch {
      failures.push(token);
    }
  });
  const legs = pools.sort(byKey).flatMap((pool) => {
    try { return directions(pool, scales); } catch { failures.push(pool.id); return []; }
  });
  const spreads = [];
  for (const buy of legs) {
    for (const sell of legs) {
      if (buy.id === sell.id || buy.tokenIn !== sell.tokenOut || buy.tokenOut !== sell.tokenIn) continue;
      if (buy.rateNum * sell.rateNum <= buy.rateDen * sell.rateDen) continue;
      spreads.push({ opportunityId: `fluid-spread:${cfg.chainId}:${buy.id}:${sell.id}:${buy.tokenIn}`,
        debtToken: buy.tokenIn, legs: [buy, sell] });
    }
  }
  return {
    chainId: cfg.chainId, blockHash, blockNumber, timestampMs, baseFeePerGasWei, maxHeadAgeMs: cfg.maxHeadAgeMs,
    failures, liquidations, spreads, legs, sources,
    async verifyHead() {
      const canonical = await read("eth_getBlockByNumber", [head.number, false]);
      if (canonical?.hash?.toLowerCase() !== blockHash) throw new Error("DISCOVERY_HEAD_REORGED");
    },
    async verifyFluidLegs(candidate, amount, inputs) {
      const calls = [];
      const checks = [];
      if (candidate.vault) {
        calls.push(vaultProbe(cfg.vaultResolver, candidate.vault, amount));
        checks.push((data) => {
          const q = decodeLiquidation(data, candidate.vault);
          return !q.usesShares && q.debtToken === candidate.debtToken && q.collateralToken === candidate.collateralToken
            && q.debtAmt === amount && q.colAmt >= inputs[0];
        });
      }
      candidate.legs.forEach((leg, i) => {
        if (leg.venue !== "fluid") return;
        calls.push(request(leg.resolver, SEL.fluidSwap, padAddress(leg.id), padBool(leg.zeroForOne),
          padUint256(inputs[i]), padUint256(0n)));
        checks.push((data) => decodeUint256At(data) >= inputs[i + 1]);
      });
      const output = await batch(calls);
      return checks.every((check, i) => check(getData(output[i])));
    },
  };
}
