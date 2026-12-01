/**
 * Uniswap `UNIfication` TokenJar / Firepit.release() long-tail basket optimizer (Wave 17-G, Lane A, DRY-RUN ONLY).
 *
 * Math spec (mirrors apex/firepit_preliq_evc_engine.py `optimize_firepit_release`, in exact BigInt USD micro-units):
 *   fixed_release_cost = UNI_burn_spot + UNI_buy_slippage + flash_fee(0 bp) + base_release_gas
 *   per token t:  net_unwind_t = spot_t - swap_fee_t - slippage_t          (costs rounded UP)
 *                 contribution_t = net_unwind_t - marginal_swap_gas_t
 *   eligible t:   not blocked, not fee-on-transfer, not illiquid, and net_unwind_t > marginal_swap_gas_t
 *   selection:    contributions are additive and positive, so the top-k by contribution (k = maxTokensPerRelease)
 *                 is the exact optimum under the per-tx token cap.
 *   long_tail_net = sum(spot) - (fixed + sum(unwind cost) + sum(marginal gas))     == selected_contribution - fixed
 *   naive_top4    = the 4 largest safe tokens by spot value only (what a WETH/USDC/USDT/WBTC bot prices)
 *   breakeven_earlier = 1 - naive_top4_contribution / selected_contribution
 *       (jar fees accrue proportionally, so the scale needed to cover `fixed` is fixed/contribution; pricing the
 *        whole basket reaches breakeven that fraction earlier — the 5-15 % edge from docs/HIDDEN_ZERO_CAPITAL_EDGES_2026.md #7)
 *
 * Nothing here signs or sends a transaction. All eth_* reads go through the read-only allowlisted RPC client.
 */
import {
  BPS, WAD, SafetyError, reqAddress, reqBig, reqBool, reqBps, reqId, reqInt, reqPos, mulDivCeil,
  freshnessSkip, getHead, callMany, defineFn, parseDecimalToScaled, readJsonFile, splitList, formatScaled, parseFlag01,
  toQuantity, rawToUsdMicro,
} from "./rpc_and_safety.mjs";

export const VERTICAL = "firepit_tokenjar_release";
export const ACTION_EXECUTE = "EXECUTE";
export const ACTION_SKIP = "SKIP";
export const NAIVE_TOP_N = 4;
export const DEFAULT_THRESHOLD_ETH_UNI_WAD = 4000n * WAD;
export const DEFAULT_THRESHOLD_L2_UNI_WAD = 2000n * WAD;
/** USD (1e18-scaled price) x raw token amount (10^decimals) -> USD micro: divide by 10^decimals * 10^12. */
const USD_WAD_TO_MICRO_DIV = 10n ** 12n;

// ABI surface (verify against the deployed contracts on the first dry-run before trusting a live read).
export const ABI = Object.freeze({
  balanceOf: defineFn("balanceOf(address)", ["address"], ["uint256"]),
  decimals: defineFn("decimals()", [], ["uint8"]),
  threshold: defineFn("threshold()", [], ["uint256"]),
  release: defineFn("release(uint256,address[],address)", ["uint256", "address[]", "address"], []),
});

export const FIREPIT_DEFAULTS = Object.freeze({
  minNetProfitUsdMicro: 25_000_000n,
  maxTokensPerRelease: 64,
  maxTelemetryAgeMs: 30_000,
});

// ---------------------------------------------------------------------------------------------------------------
// Pure core
// ---------------------------------------------------------------------------------------------------------------
function normalizeBalance(b) {
  if (!b || typeof b !== "object") throw new SafetyError("INVALID_INPUT", "balance must be an object");
  const out = {
    tokenId: reqId("tokenId", b.tokenId),
    symbol: reqId("symbol", b.symbol),
    spotValueUsdMicro: reqBig("spotValueUsdMicro", b.spotValueUsdMicro),
    dexUnwindSlippageBps: reqBps("dexUnwindSlippageBps", b.dexUnwindSlippageBps),
    dexSwapFeeBps: reqBps("dexSwapFeeBps", b.dexSwapFeeBps),
    marginalSwapGasUsdMicro: reqBig("marginalSwapGasUsdMicro", b.marginalSwapGasUsdMicro),
    feeOnTransfer: reqBool("feeOnTransfer", b.feeOnTransfer ?? false),
    illiquid: reqBool("illiquid", b.illiquid ?? false),
    blocked: reqBool("blocked", b.blocked ?? false),
  };
  if (out.dexUnwindSlippageBps + out.dexSwapFeeBps >= BPS) throw new SafetyError("INVALID_INPUT", "slippage + swap fee must be < 10000 bps");
  return out;
}

export function normalizeFirepitOpportunity(o) {
  if (!o || typeof o !== "object") throw new SafetyError("INVALID_INPUT", "opportunity must be an object");
  if (!Array.isArray(o.balances) || o.balances.length === 0) throw new SafetyError("INVALID_INPUT", "balances must be a non-empty array");
  if (o.balances.length > 512) throw new SafetyError("INVALID_INPUT", "too many jar tokens");
  const balances = o.balances.map(normalizeBalance);
  const seen = new Set();
  for (const b of balances) {
    if (seen.has(b.tokenId)) throw new SafetyError("INVALID_INPUT", `duplicate tokenId ${b.tokenId}`);
    seen.add(b.tokenId);
  }
  return {
    opportunityId: reqId("opportunityId", o.opportunityId),
    chain: reqId("chain", String(o.chain).toLowerCase()),
    tokenJarId: reqId("tokenJarId", o.tokenJarId),
    thresholdUniWad: reqPos("thresholdUniWad", o.thresholdUniWad),
    uniPriceUsdWad: reqPos("uniPriceUsdWad", o.uniPriceUsdWad),
    uniBuySlippageBps: reqBps("uniBuySlippageBps", o.uniBuySlippageBps),
    baseReleaseGasUsdMicro: reqBig("baseReleaseGasUsdMicro", o.baseReleaseGasUsdMicro),
    flashLoanFeeBps: reqBps("flashLoanFeeBps", o.flashLoanFeeBps ?? 0n),
    timestampMs: reqInt("timestampMs", o.timestampMs, { min: 0, max: 253_402_300_799_999 }),
    balances,
  };
}

export function normalizeFirepitCfg(c = FIREPIT_DEFAULTS) {
  return {
    minNetProfitUsdMicro: reqPos("minNetProfitUsdMicro", c.minNetProfitUsdMicro ?? FIREPIT_DEFAULTS.minNetProfitUsdMicro),
    maxTokensPerRelease: reqInt("maxTokensPerRelease", c.maxTokensPerRelease ?? FIREPIT_DEFAULTS.maxTokensPerRelease, { min: 1, max: 256 }),
    maxTelemetryAgeMs: reqInt("maxTelemetryAgeMs", c.maxTelemetryAgeMs ?? FIREPIT_DEFAULTS.maxTelemetryAgeMs, { min: 0 }),
  };
}

const cmpDesc = (a, b) => (a === b ? 0 : a > b ? -1 : 1);

/**
 * Select the optimal safe subset for Firepit.release() and contrast it with a naive top-4 bot.
 * Fails closed: stale/future telemetry, empty safe set, sub-breakeven basket and sub-hurdle profit all SKIP.
 */
export function optimizeFirepitRelease(rawOpp, rawCfg = FIREPIT_DEFAULTS, nowMs = null) {
  const opp = normalizeFirepitOpportunity(rawOpp);
  const cfg = normalizeFirepitCfg(rawCfg);
  const staleness = freshnessSkip(opp.timestampMs, nowMs, cfg.maxTelemetryAgeMs);

  const uniBurnSpot = mulDivCeil(opp.thresholdUniWad, opp.uniPriceUsdWad, WAD * USD_WAD_TO_MICRO_DIV);
  const uniBuySlip = mulDivCeil(uniBurnSpot, opp.uniBuySlippageBps, BPS);
  const uniTotal = uniBurnSpot + uniBuySlip;
  const flashFee = mulDivCeil(uniTotal, opp.flashLoanFeeBps, BPS);
  const baseGas = opp.baseReleaseGasUsdMicro;
  const fixedCost = uniTotal + flashFee + baseGas;

  const counts = { feeOnTransfer: 0, illiquid: 0, blocked: 0, dust: 0, cap: 0 };
  const entries = opp.balances.map((t) => {
    const fee = mulDivCeil(t.spotValueUsdMicro, t.dexSwapFeeBps, BPS);
    const slip = mulDivCeil(t.spotValueUsdMicro, t.dexUnwindSlippageBps, BPS);
    const netUnwind = t.spotValueUsdMicro - fee - slip;
    const contrib = netUnwind - t.marginalSwapGasUsdMicro;
    let reason = null;
    if (t.blocked) {
      reason = "EXCLUDED_BLOCKED";
      counts.blocked++;
    } else if (t.feeOnTransfer && t.illiquid) {
      reason = "EXCLUDED_FEE_ON_TRANSFER_AND_ILLIQUID";
      counts.feeOnTransfer++;
      counts.illiquid++;
    } else if (t.feeOnTransfer) {
      reason = "EXCLUDED_FEE_ON_TRANSFER";
      counts.feeOnTransfer++;
    } else if (t.illiquid) {
      reason = "EXCLUDED_ILLIQUID";
      counts.illiquid++;
    } else if (netUnwind <= t.marginalSwapGasUsdMicro) {
      reason = "EXCLUDED_DUST_BELOW_MARGINAL_GAS";
      counts.dust++;
    }
    return { t, spot: t.spotValueUsdMicro, fee, slip, netUnwind, gas: t.marginalSwapGasUsdMicro, contrib, reason };
  });

  const safe = entries.filter((e) => e.reason === null);
  const ranked = [...safe].sort((a, b) => cmpDesc(a.contrib, b.contrib) || cmpDesc(a.spot, b.spot) || (a.t.tokenId < b.t.tokenId ? -1 : 1));
  const chosen = ranked.slice(0, cfg.maxTokensPerRelease);
  counts.cap = ranked.length - chosen.length;
  const chosenIds = new Set(chosen.map((e) => e.t.tokenId));

  const tokenEvaluations = entries.map((e) => ({
    tokenId: e.t.tokenId,
    symbol: e.t.symbol,
    selected: chosenIds.has(e.t.tokenId),
    exclusionReason: e.reason ?? (chosenIds.has(e.t.tokenId) ? null : "EXCLUDED_MAX_TOKENS_PER_RELEASE_CAP"),
    spotValueUsdMicro: e.spot,
    dexSwapFeeUsdMicro: e.fee,
    dexSlippageUsdMicro: e.slip,
    tokenNetUnwindUsdMicro: e.netUnwind,
    marginalSwapGasUsdMicro: e.gas,
    netMarginalContributionUsdMicro: e.contrib,
  }));

  const sum = (arr, f) => arr.reduce((s, e) => s + f(e), 0n);
  const selGross = sum(chosen, (e) => e.spot);
  const selUnwindCost = sum(chosen, (e) => e.fee + e.slip);
  const selNetUnwind = selGross - selUnwindCost;
  const selGas = sum(chosen, (e) => e.gas);
  const selContrib = selNetUnwind - selGas;

  const grossProfit = selGross;
  const totalCost = fixedCost + selUnwindCost + selGas;
  const longTailNet = grossProfit - totalCost; // == selContrib - fixedCost (checked by tests)

  const naive = [...safe].sort((a, b) => cmpDesc(a.spot, b.spot) || (a.t.tokenId < b.t.tokenId ? -1 : 1)).slice(0, NAIVE_TOP_N);
  const naiveContrib = sum(naive, (e) => e.contrib);
  const naiveNet = naiveContrib - fixedCost;
  const alpha = longTailNet - naiveNet;

  let earlierBps = 0n;
  if (selContrib > 0n && naiveContrib > 0n) {
    earlierBps = ((selContrib - naiveContrib) * BPS) / selContrib;
    if (earlierBps < 0n) earlierBps = 0n;
  } else if (selContrib > 0n && naiveContrib <= 0n) earlierBps = BPS;
  const beatsNaive = longTailNet > 0n && naiveNet <= 0n;

  let skipReason = staleness;
  if (skipReason === null) {
    if (chosen.length === 0) skipReason = "NO_SAFE_PROFITABLE_TOKENS_IN_JAR";
    else if (longTailNet <= 0n) skipReason = "BASKET_BELOW_UNI_BURN_BREAKEVEN";
    else if (longTailNet < cfg.minNetProfitUsdMicro) skipReason = "BELOW_MIN_NET_PROFIT_HURDLE";
  }
  const executable = skipReason === null;

  return {
    vertical: VERTICAL,
    opportunityId: opp.opportunityId,
    chain: opp.chain,
    tokenJarId: opp.tokenJarId,
    action: executable ? ACTION_EXECUTE : ACTION_SKIP,
    executable,
    skipReason,
    zeroCollateralRequired: true,
    zeroBpFlashFinancing: opp.flashLoanFeeBps === 0n,
    totalJarTokens: opp.balances.length,
    selectedTokenCount: chosen.length,
    excludedFeeOnTransferCount: counts.feeOnTransfer,
    excludedIlliquidCount: counts.illiquid,
    excludedBlockedCount: counts.blocked,
    excludedDustCount: counts.dust,
    excludedCapCount: counts.cap,
    selectedTokenIds: chosen.map((e) => e.t.tokenId),
    naiveTop4TokenIds: naive.map((e) => e.t.tokenId),
    thresholdUniWad: opp.thresholdUniWad,
    uniBurnSpotUsdMicro: uniBurnSpot,
    uniBuySlippageUsdMicro: uniBuySlip,
    flashLoanFeeUsdMicro: flashFee,
    baseReleaseGasUsdMicro: baseGas,
    fixedReleaseCostUsdMicro: fixedCost,
    selectedGrossSpotUsdMicro: selGross,
    selectedUnwindCostUsdMicro: selUnwindCost,
    selectedNetUnwindUsdMicro: selNetUnwind,
    selectedMarginalGasUsdMicro: selGas,
    selectedNetContributionUsdMicro: selContrib,
    naiveTop4ContributionUsdMicro: naiveContrib,
    naiveTop4NetUsdMicro: naiveNet,
    longTailBasketNetUsdMicro: longTailNet,
    longTailAlphaUsdMicro: alpha,
    breakevenEarlierBps: earlierBps,
    breakevenEarlierPct: formatScaled(earlierBps, 2),
    beatsNaiveTop4EarlyBreakeven: beatsNaive,
    grossProfitUsdMicro: grossProfit,
    totalCostUsdMicro: totalCost,
    rawNetProfitUsdMicro: longTailNet,
    executableNetProfitUsdMicro: executable ? longTailNet : 0n,
    telemetryTimestampMs: opp.timestampMs,
    tokenEvaluations,
  };
}

/**
 * Dry-run simulation of Firepit.release(): builds the ordered step list with a signed USD-micro delta per step and
 * proves the steps reconcile to the optimizer's net (a self-check, not a broadcast). Never sends anything.
 */
export function simulateFirepitRelease(result, { recipient = null, nonce = null } = {}) {
  const steps = [];
  steps.push({ op: "acquire_resource_token", token: "UNI", amountWad: result.thresholdUniWad, usdDeltaMicro: -(result.uniBurnSpotUsdMicro + result.uniBuySlippageUsdMicro), financing: result.zeroBpFlashFinancing ? "flash_0bp" : "flash_fee_bps" });
  if (result.flashLoanFeeUsdMicro > 0n) steps.push({ op: "flash_fee", usdDeltaMicro: -result.flashLoanFeeUsdMicro });
  // Firepit.release burns the UNI threshold and pays the selected basket out of the TokenJar (valued at spot).
  steps.push({ op: "Firepit.release", assets: [...result.selectedTokenIds], nonce, recipient, usdDeltaMicro: result.selectedGrossSpotUsdMicro });
  steps.push({ op: "release_gas", usdDeltaMicro: -result.baseReleaseGasUsdMicro });
  for (const te of result.tokenEvaluations) {
    if (!te.selected) continue;
    steps.push({ op: "unwind", token: te.tokenId, symbol: te.symbol, usdDeltaMicro: -(te.dexSwapFeeUsdMicro + te.dexSlippageUsdMicro + te.marginalSwapGasUsdMicro) });
  }
  const net = steps.reduce((s, st) => s + st.usdDeltaMicro, 0n);
  return { steps, simulatedNetUsdMicro: net, consistent: net === result.rawNetProfitUsdMicro };
}

/** Dry-run plan (alert) for the runner. dryRun is always true; there is no broadcast field to flip. */
export function planFirepitRelease(result, cfg = FIREPIT_DEFAULTS, ctx = {}) {
  const c = normalizeFirepitCfg(cfg);
  const sim = simulateFirepitRelease(result, ctx);
  return {
    kind: "FIREPIT_RELEASE_PLAN",
    dryRun: true,
    broadcast: false,
    wouldExecute: result.executable && sim.consistent,
    opportunityId: result.opportunityId,
    chain: result.chain,
    tokenJarId: result.tokenJarId,
    assetCount: result.selectedTokenCount,
    assets: [...result.selectedTokenIds],
    minProfitUsdMicro: c.minNetProfitUsdMicro,
    expectedNetUsdMicro: result.rawNetProfitUsdMicro,
    breakevenEarlierPct: result.breakevenEarlierPct,
    longTailAlphaUsdMicro: result.longTailAlphaUsdMicro,
    simulation: sim,
    abiSignature: ABI.release.sig,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Operator-supplied inputs (token list + off-chain quotes). Strict schema, fail closed.
// ---------------------------------------------------------------------------------------------------------------
export function parseTokenList(json) {
  if (!Array.isArray(json) || json.length === 0 || json.length > 256) throw new SafetyError("INPUT_FILE_INVALID", "token list must be a non-empty array of at most 256 tokens");
  const seen = new Set();
  return json.map((t, i) => {
    if (!t || typeof t !== "object") throw new SafetyError("INPUT_FILE_INVALID", `token[${i}] must be an object`);
    const address = reqAddress(`token[${i}].address`, t.address);
    if (seen.has(address)) throw new SafetyError("INPUT_FILE_INVALID", `duplicate token ${address}`);
    seen.add(address);
    return {
      address,
      symbol: reqId(`token[${i}].symbol`, t.symbol),
      decimals: reqInt(`token[${i}].decimals`, t.decimals, { min: 0, max: 36 }),
      feeOnTransfer: reqBool("feeOnTransfer", t.feeOnTransfer ?? false),
      illiquid: reqBool("illiquid", t.illiquid ?? false),
      blocked: reqBool("blocked", t.blocked ?? false),
    };
  });
}
export function parseQuotes(json) {
  if (!json || typeof json !== "object" || !json.tokens || typeof json.tokens !== "object") throw new SafetyError("INPUT_FILE_INVALID", "quotes file needs a tokens object");
  const tokens = {};
  for (const [addr, q] of Object.entries(json.tokens)) {
    if (!q || typeof q !== "object") throw new SafetyError("INPUT_FILE_INVALID", "quote entry must be an object");
    tokens[reqAddress("quote address", addr)] = {
      priceUsdWad: parseDecimalToScaled("priceUsd", q.priceUsd, 18),
      unwindSlippageBps: reqBps("unwindSlippageBps", parseDecimalToScaled("unwindSlippageBps", q.unwindSlippageBps, 0)),
      swapFeeBps: reqBps("swapFeeBps", parseDecimalToScaled("swapFeeBps", q.swapFeeBps, 0)),
      marginalGasUsdMicro: parseDecimalToScaled("marginalGasUsd", q.marginalGasUsd, 6),
      feeOnTransfer: reqBool("feeOnTransfer", q.feeOnTransfer ?? false),
      illiquid: reqBool("illiquid", q.illiquid ?? false),
    };
  }
  return {
    generatedAtMs: reqInt("generatedAtMs", json.generatedAtMs, { min: 1 }),
    uniPriceUsdWad: reqPos("uniPriceUsd", parseDecimalToScaled("uniPriceUsd", json.uniPriceUsd, 18)),
    uniBuySlippageBps: reqBps("uniBuySlippageBps", parseDecimalToScaled("uniBuySlippageBps", json.uniBuySlippageBps, 0)),
    baseReleaseGasUsdMicro: parseDecimalToScaled("baseReleaseGasUsd", json.baseReleaseGasUsd, 6),
    tokens,
  };
}

// ---------------------------------------------------------------------------------------------------------------
// Config (env) + I/O collection + scan
// ---------------------------------------------------------------------------------------------------------------
export function firepitConfigFromEnv(env = process.env) {
  const urls = splitList(env.FIREPIT_RPC_URLS || env.HIDDEN_EDGES_RPC_URLS);
  const thresholdUni = env.FIREPIT_THRESHOLD_UNI ? parseDecimalToScaled("FIREPIT_THRESHOLD_UNI", env.FIREPIT_THRESHOLD_UNI, 18) : DEFAULT_THRESHOLD_ETH_UNI_WAD;
  return {
    enabled: parseFlag01("FIREPIT_ENABLED", env.FIREPIT_ENABLED, true),
    rpcUrls: urls,
    chainId: reqInt("FIREPIT_CHAIN_ID", Number(env.FIREPIT_CHAIN_ID || 1), { min: 1 }),
    chain: String(env.FIREPIT_CHAIN_NAME || "ethereum").toLowerCase(),
    tokenJar: env.FIREPIT_TOKEN_JAR ? reqAddress("FIREPIT_TOKEN_JAR", env.FIREPIT_TOKEN_JAR) : null,
    firepit: env.FIREPIT_CONTRACT ? reqAddress("FIREPIT_CONTRACT", env.FIREPIT_CONTRACT) : null,
    thresholdUniWad: reqPos("FIREPIT_THRESHOLD_UNI", thresholdUni),
    tokenListFile: env.FIREPIT_TOKEN_LIST_FILE || null,
    quotesFile: env.FIREPIT_QUOTES_FILE || null,
    blockedTokens: new Set(splitList(env.FIREPIT_BLOCKED_TOKENS).map((a) => reqAddress("FIREPIT_BLOCKED_TOKENS", a))),
    maxQuoteAgeMs: reqInt("FIREPIT_MAX_QUOTE_AGE_S", Number(env.FIREPIT_MAX_QUOTE_AGE_S || 120), { min: 1 }) * 1000,
    maxHeadLagS: reqInt("FIREPIT_MAX_HEAD_LAG_S", Number(env.FIREPIT_MAX_HEAD_LAG_S || 90), { min: 1 }),
    flashLoanFeeBps: reqBps("FIREPIT_FLASH_FEE_BPS", BigInt(env.FIREPIT_FLASH_FEE_BPS || "0")),
    optimizer: {
      minNetProfitUsdMicro: parseDecimalToScaled("FIREPIT_MIN_NET_PROFIT_USD", env.FIREPIT_MIN_NET_PROFIT_USD || "25", 6),
      maxTokensPerRelease: reqInt("FIREPIT_MAX_TOKENS_PER_RELEASE", Number(env.FIREPIT_MAX_TOKENS_PER_RELEASE || 64), { min: 1, max: 256 }),
      maxTelemetryAgeMs: reqInt("FIREPIT_MAX_TELEMETRY_AGE_MS", Number(env.FIREPIT_MAX_TELEMETRY_AGE_MS || 30_000), { min: 1 }),
    },
  };
}

/** Read the jar, price it with the operator's quotes, and build one opportunity. Throws SafetyError on any bad data. */
export async function collectFirepit({ cfg, rpc, nowMs, tokens, quotes, staticCache = null }) {
  const head = await getHead(rpc);
  const lag = BigInt(Math.floor(nowMs / 1000)) - head.timestampS;
  if (lag > BigInt(cfg.maxHeadLagS)) throw new SafetyError("STALE_HEAD", `head is ${lag}s behind the PC clock`);
  if (lag < -30n) throw new SafetyError("FUTURE_HEAD", "head timestamp is ahead of the PC clock by more than 30s");
  const blockTag = toQuantity(head.number);
  if (nowMs - quotes.generatedAtMs > cfg.maxQuoteAgeMs) throw new SafetyError("STALE_QUOTES", "off-chain quotes are older than FIREPIT_MAX_QUOTE_AGE_S");
  if (quotes.generatedAtMs > nowMs) throw new SafetyError("FUTURE_QUOTES", "quotes are stamped in the future");

  const items = [];
  const balIdx = new Array(tokens.length);
  const decIdx = new Array(tokens.length).fill(-1);
  const cachedDec = new Array(tokens.length).fill(undefined);
  let staticCacheHits = 0;
  let staticCacheMisses = 0;

  for (let i = 0; i < tokens.length; i++) {
    const t = tokens[i];
    balIdx[i] = items.length;
    items.push({ target: t.address, fn: ABI.balanceOf, args: [cfg.tokenJar] });
    const decKey = `firepit:${cfg.chainId}:decimals:${t.address}`;
    const hit = staticCache ? staticCache.get(decKey, nowMs) : undefined;
    if (hit !== undefined) {
      cachedDec[i] = hit;
      staticCacheHits++;
    } else {
      if (staticCache) staticCacheMisses++;
      decIdx[i] = items.length;
      items.push({ target: t.address, fn: ABI.decimals, args: [] });
    }
  }

  let thresholdIdx = -1;
  let cachedThreshold;
  const thresholdKey = cfg.firepit ? `firepit:${cfg.chainId}:threshold:${cfg.firepit}` : null;
  if (cfg.firepit) {
    cachedThreshold = staticCache ? staticCache.get(thresholdKey, nowMs) : undefined;
    if (cachedThreshold !== undefined) {
      staticCacheHits++;
    } else {
      if (staticCache) staticCacheMisses++;
      thresholdIdx = items.length;
      items.push({ target: cfg.firepit, fn: ABI.threshold, args: [] });
    }
  }

  const res = await callMany(rpc, items, { blockTag });
  const recvMs = nowMs; // receipt clock: the PC time the replies were accepted

  let thresholdUniWad = cfg.thresholdUniWad;
  let thresholdSource = "config";
  if (cfg.firepit) {
    if (cachedThreshold !== undefined) {
      thresholdUniWad = cachedThreshold;
      thresholdSource = "cache";
    } else {
      const r = res[thresholdIdx];
      if (!r.ok || r.value[0] <= 0n) throw new SafetyError("THRESHOLD_UNAVAILABLE", "Firepit.threshold() did not return a positive value");
      thresholdUniWad = r.value[0];
      thresholdSource = "chain";
      if (staticCache) staticCache.set(thresholdKey, thresholdUniWad, nowMs);
    }
  }

  let readFailures = 0;
  const balances = [];
  for (let i = 0; i < tokens.length; i++) {
    const t = tokens[i];
    const bal = res[balIdx[i]];
    let chainDec;
    if (cachedDec[i] !== undefined) {
      chainDec = cachedDec[i];
    } else {
      const dec = res[decIdx[i]];
      if (!dec.ok) {
        readFailures++;
        continue;
      }
      chainDec = Number(dec.value[0]);
      if (staticCache) staticCache.set(`firepit:${cfg.chainId}:decimals:${t.address}`, chainDec, nowMs);
    }
    if (!bal.ok) {
      readFailures++;
      continue;
    }
    const raw = bal.value[0];
    if (raw === 0n) continue;
    const q = quotes.tokens[t.address];
    const decimalsMismatch = chainDec !== t.decimals;
    const blocked = t.blocked || cfg.blockedTokens.has(t.address) || decimalsMismatch;
    const illiquid = t.illiquid || !q || q.illiquid;
    balances.push({
      tokenId: t.address,
      symbol: t.symbol,
      spotValueUsdMicro: q ? rawToUsdMicro(raw, t.decimals, q.priceUsdWad) : 0n,
      dexUnwindSlippageBps: q ? q.unwindSlippageBps : 0n,
      dexSwapFeeBps: q ? q.swapFeeBps : 0n,
      marginalSwapGasUsdMicro: q ? q.marginalGasUsdMicro : 0n,
      feeOnTransfer: t.feeOnTransfer || (q?.feeOnTransfer ?? false),
      illiquid,
      blocked,
    });
  }
  if (tokens.length > 0 && readFailures * 2 > tokens.length) throw new SafetyError("JAR_READ_UNRELIABLE", `${readFailures}/${tokens.length} token reads failed`);
  if (balances.length === 0) throw new SafetyError("JAR_EMPTY", "TokenJar holds none of the listed tokens");

  return {
    opportunity: {
      opportunityId: `firepit:${cfg.chain}:${head.number}`,
      chain: cfg.chain,
      tokenJarId: cfg.tokenJar,
      thresholdUniWad,
      uniPriceUsdWad: quotes.uniPriceUsdWad,
      uniBuySlippageBps: quotes.uniBuySlippageBps,
      baseReleaseGasUsdMicro: quotes.baseReleaseGasUsdMicro,
      flashLoanFeeBps: cfg.flashLoanFeeBps,
      timestampMs: recvMs,
      balances,
    },
    meta: { block: head.number, thresholdSource, readFailures, staticCacheHits, staticCacheMisses },
  };
}

/** Deterministic offline fixture: a jar where the long tail beats a top-4-only bot by ~10 % (breakeven earlier). */
export function sampleFirepitOpportunity(nowMs) {
  const usd = (n) => BigInt(n) * 1_000_000n;
  const mk = (id, symbol, spot, extra = {}) => ({ tokenId: `0x${id.toString(16).padStart(40, "0")}`, symbol, spotValueUsdMicro: usd(spot), dexUnwindSlippageBps: 10n, dexSwapFeeBps: 5n, marginalSwapGasUsdMicro: usd(3), feeOnTransfer: false, illiquid: false, blocked: false, ...extra });
  const balances = [mk(1, "WETH", 40_000), mk(2, "USDC", 25_000), mk(3, "WBTC", 15_000), mk(4, "USDT", 12_000)];
  for (let i = 0; i < 20; i++) balances.push(mk(100 + i, `LT${String(i + 1).padStart(2, "0")}`, 550, { marginalSwapGasUsdMicro: usd(2) }));
  balances.push(mk(200, "TAXTOKEN", 8_000, { feeOnTransfer: true }), mk(201, "GHOSTCOIN", 5_000, { illiquid: true }), mk(202, "BLOCKED1", 4_000, { blocked: true }), mk(203, "DUSTY", 1, { marginalSwapGasUsdMicro: usd(2) }));
  return {
    opportunityId: "sample:firepit:eth",
    chain: "ethereum",
    tokenJarId: "sample-token-jar",
    thresholdUniWad: DEFAULT_THRESHOLD_ETH_UNI_WAD,
    uniPriceUsdWad: 7_500_000_000_000_000_000n,
    uniBuySlippageBps: 25n,
    baseReleaseGasUsdMicro: usd(40),
    flashLoanFeeBps: 0n,
    timestampMs: nowMs,
    balances,
  };
}

export async function scanFirepit({ cfg, rpc = null, nowMs, sample = false, readFile = readJsonFile, staticCache = null }) {
  const base = { scanner: "firepit", results: [], plans: [], summary: {} };
  if (!cfg.enabled) return { ...base, status: "DISABLED" };
  try {
    let opportunity;
    let meta = {};
    if (sample) {
      opportunity = sampleFirepitOpportunity(nowMs);
      meta = { sample: true };
    } else {
      if (!cfg.rpcUrls.length || !cfg.tokenJar || !cfg.tokenListFile || !cfg.quotesFile || !rpc) {
        return { ...base, status: "UNCONFIGURED", summary: { missing: ["rpcUrls", "tokenJar", "tokenListFile", "quotesFile"].filter((k) => (k === "rpcUrls" ? !cfg.rpcUrls.length : !cfg[k])) } };
      }
      const tokens = parseTokenList(readFile("FIREPIT_TOKEN_LIST_FILE", cfg.tokenListFile));
      const quotes = parseQuotes(readFile("FIREPIT_QUOTES_FILE", cfg.quotesFile));
      ({ opportunity, meta } = await collectFirepit({ cfg, rpc, nowMs, tokens, quotes, staticCache }));
    }
    const result = optimizeFirepitRelease(opportunity, cfg.optimizer, nowMs);
    const plans = result.executable ? [planFirepitRelease(result, cfg.optimizer)] : [];
    return {
      ...base,
      status: "OK",
      results: [result],
      plans,
      summary: { ...meta, action: result.action, skipReason: result.skipReason, selectedTokens: result.selectedTokenCount, netUsdMicro: result.rawNetProfitUsdMicro, breakevenEarlierPct: result.breakevenEarlierPct },
    };
  } catch (e) {
    return { ...base, status: "ERROR", error: e?.code || "SCAN_FAILED", summary: { detail: String(e?.message ?? e).slice(0, 200) } };
  }
}
