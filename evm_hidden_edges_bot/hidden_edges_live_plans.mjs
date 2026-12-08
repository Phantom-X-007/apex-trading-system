/**
 * APEX Wave 58 PR-B8 (Lane B) — evm_hidden_edges_bot live plans.
 *
 *   Morpho PreLiquidation (READY plans) -> ApexAtomicFlashExecutorV3.executeMorphoPreLiq(preLiq, abi.encode(borrower,
 *     seized, 0), unwindSteps, loanToken, minProfit). The unwind route (collateral -> loan token) is an owner-verified
 *     template per market (HIDDEN_EDGES_MORPHO_ROUTES_JSON); the executor enforces loanToken profit >= minProfit
 *     atomically, and the session signs with minProfit just under the probed on-chain profit.
 *   Euler V2 (executable EVC batch plans) -> a direct EOA call to EVC.batch(BatchItem[]): enableController +
 *     enableCollateral + liquidate(violator, collateral, maxRepay, minYield) per leg, with maxRepay / maxYield read
 *     fresh from the vault's checkLiquidation(liquidator, violator, collateral), followed by the owner's unwind items
 *     (HIDDEN_EDGES_EULER_ROUTES_JSON per liability vault) that MUST end with a SwapVerifier verifyDebtMax(vault,
 *     liquidator, 0, deadline): a liquidation that cannot repay its whole debt reverts. The EVC is called directly by
 *     the EOA and never allowlisted on the V3 executor.
 *   Firepit TokenJar alerts stay dry-run (no live path).
 *   Armed execution runs on every chain the shared signer has an L1 fee model for (l1FeeModelOf: L1, Arbitrum IN_GAS,
 *   OP Stack). The signer charges a rollup's L1 data fee itself; this bot never deducts it. Any other chain is
 *   scan-only when armed (L2_L1_DATA_FEE_UNACCOUNTED).
 *   W68 review round 5: Morpho V3 plans (an on-chain minProfit) run on every such chain. Euler EOA plans have no
 *   on-chain profit floor (verifyDebtMax only proves the debt is repaid) and their expected profit is the scanner's
 *   static estimate, so they run ONLY where l1FeeModelOf is "L1" (no L1 data fee): on a rollup they are refused
 *   (EULER_ROLLUP_NO_PROFIT_FLOOR). Every Euler plan carries a realizedProbe on its route's profit token, so a landing
 *   that delivered less than its gas is charged to the breaker (SUCCESS_NET_LOSS).
 */

import {
  abiDecode,
  bindV3Route,
  encodeEvcBatch,
  encodeEvcEnableCollateral,
  encodeEvcEnableController,
  encodeEvkDisableController,
  encodeEvkLiquidate,
  encodeEvkRepayWithShares,
  encodeFunctionCall,
  encodeVerifyDebtMax,
  isWrappedNativeToken,
  NATIVE,
  parseRouteTable,
  usdMicroToWei,
} from "../keepers_evm/executor_v3_encoder.mjs";
import {
  LiveSignerError, ZERO_ADDRESS, functionSelector, isValidAddress, l1FeeModelOf, nativeUsdMicroForChain, nativeUsdMicroFromEnv, parseUrlList, revertDataOf,
} from "../keepers_evm/evm_live_signer.mjs";
import { mapLimit, parseDecimalToScaled, rpcProviderKey } from "./rpc_and_safety.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
/** The higher of two positive BigInt block numbers (a non-BigInt side is ignored; neither: undefined). */
const maxBlock = (a, b) => {
  const ok = (x) => typeof x === "bigint" && x > 0n;
  if (!ok(a)) return ok(b) ? b : a;
  return ok(b) && b > a ? b : a;
};
const CHECK_LIQUIDATION_SIG = "checkLiquidation(address,address,address)";
export const PRELIQUIDATE_TYPES = ["address", "uint256", "uint256", "bytes"];

/**
 * The chains this bot forwards a plan on when armed are exactly the chains the shared signer
 * (keepers_evm/evm_live_signer.mjs) has an L1 fee model for: l1FeeModelOf is imported, never copied, so the two can
 * never disagree. On an OP Stack chain the signer reads the L1 data fee and operator fee itself and deducts them from
 * the expected profit in every money check; on Arbitrum the fee is inside gas; an L1 chain has none. No bot-level fee
 * deduction exists here (it would double-charge). A chain the signer has no model for (an unknown id, Blast, Linea,
 * Scroll, zkSync, ...) is refused before the signer. No env var, route or plan field adds a chain.
 */
export const SCAN_ONLY_REASON = "L2_L1_DATA_FEE_UNACCOUNTED";
const strictInt = (v, min, max) => typeof v === "number" && Number.isSafeInteger(v) && v >= min && v <= max;

/** True when a plan on `chainId` may go to the signer: a plain safe integer the signer has an L1 fee model for. */
export const isArmedExecutionChain = (chainId) => strictInt(chainId, 1, Number.MAX_SAFE_INTEGER) && l1FeeModelOf(chainId) !== null;

/** Chains whose block time is Ethereum's 12 s slot, the Morpho scanner's default; any other armed Morpho chain must set MORPHO_BLOCK_TIME_MS. */
export const TWELVE_SECOND_CHAIN_IDS = Object.freeze([1, 11155111]);

/**
 * W69 armed preflight (as keepers_evm's ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS): every enabled Morpho / Euler scan plane
 * on an armed chain needs URLs on >= 2 DISTINCT providers (rpcProviderKey: two subdomains of one provider are one), so
 * the scan quorum always has a second witness. Returns the problems (empty: none). No I/O.
 */
export function armedScanHostProblems(armedConfig, cfg) {
  const problems = [];
  const armed = armedConfig?.chains instanceof Map ? armedConfig.chains : new Map();
  for (const [sc, env] of [[cfg?.morpho, "MORPHO_RPC_URLS"], [cfg?.euler, "EULER_RPC_URLS"]]) {
    // (no URL: no scan plane, the scanner reports UNCONFIGURED and plans nothing)
    if (!sc?.enabled || !armed.has(sc.chainId) || !Array.isArray(sc.rpcUrls) || !sc.rpcUrls.length) continue;
    const hosts = new Set(sc.rpcUrls.map(rpcProviderKey).filter(Boolean));
    if (hosts.size < 2) problems.push(`ARMED_CHAIN_NEEDS_TWO_SCAN_RPC_HOSTS: chain ${sc.chainId}: ${hosts.size} distinct scan RPC host(s); set ${env} to at least two providers`);
  }
  return problems;
}

const HASH_RE = /^0x[0-9a-fA-F]{64}$/;
const askOnce = (p, method, params) => (typeof p.callAt === "function" ? p.callAt(0, method, params) : p.call(method, params));
/** W69 r2: an explicit EVM revert (code 3, revert data, "execution reverted") is an ANSWER, never "no answer". */
const isRevertAnswer = (err) => err?.transport !== true && (err?.rpcCode === 3 || revertDataOf(err) !== null || /execution reverted/i.test(String(err?.message ?? "")));
/**
 * W69 attack matrix: one eth_call at block `blockHash` (EIP-1898, requireCanonical) on EVERY probe (one read client
 * per signer URL, tagged with its `provider`), all in parallel. The answer is returned only when >= 2 DISTINCT
 * providers answered the same bytes (hex case ignored) and no probe answered anything else. A probe that fails or has
 * no such block is no answer, never agreement. r2: any well-formed disagreement among the providers that answered
 * refuses, an explicit revert included (two successes never outvote one revert), and an agreed revert or an agreed
 * empty answer is no state at all. Refusals: SCAN_BLOCK_HASH_UNBOUND (no hash), SCAN_STATE_MISMATCH (two answers
 * differ), SCAN_STATE_EMPTY (every answer reverted or empty), SCAN_STATE_UNCONFIRMED (fewer than 2 distinct providers).
 */
export async function quorumEthCall(probes, call, blockHash) {
  if (typeof blockHash !== "string" || !HASH_RE.test(blockHash)) throw new LiveSignerError("SCAN_BLOCK_HASH_UNBOUND", "a priced read needs the scan block's hash");
  const list = Array.isArray(probes) ? probes : [];
  const got = await Promise.allSettled(list.map((p) => askOnce(p, "eth_call", [call, { blockHash: lc(blockHash), requireCanonical: true }])));
  const answers = got.flatMap((g, i) => {
    const provider = list[i].provider ?? null;
    if (g.status === "fulfilled") return [{ provider, data: typeof g.value === "string" && /^0x([0-9a-fA-F]{2})*$/.test(g.value) ? lc(g.value) : null }];
    return isRevertAnswer(g.reason) ? [{ provider, data: `revert:${revertDataOf(g.reason) ?? ""}` }] : [];
  });
  const at = `${String(call?.to).slice(0, 42)} at block ${blockHash.slice(0, 18)}`;
  const odd = answers.find((a) => a.data === null || a.data !== answers[0].data);
  if (odd) throw new LiveSignerError("SCAN_STATE_MISMATCH", `signer providers answered ${at} differently${String(odd.data).startsWith("revert:") || String(answers[0].data).startsWith("revert:") ? " (one reverted)" : ""}`);
  const providers = new Set(answers.map((a) => a.provider).filter(Boolean));
  if (providers.size < 2) {
    const why = got.find((g) => g.status === "rejected")?.reason;
    throw new LiveSignerError("SCAN_STATE_UNCONFIRMED", `${providers.size} distinct signer provider(s) answered ${at}, 2 required${why ? ` (${String(why?.message ?? why).slice(0, 80)})` : ""}`);
  }
  if (answers[0].data === "0x" || answers[0].data.startsWith("revert:")) throw new LiveSignerError("SCAN_STATE_EMPTY", `signer providers agree ${at} ${answers[0].data === "0x" ? "returned no data" : "reverted"}`);
  return answers[0].data;
}

/** null when a plan on `chainId` may go to the signer, else the skip reason. Only a safe integer chain id can pass. */
export function armedChainRefusal(chainId) {
  if (!strictInt(chainId, 1, Number.MAX_SAFE_INTEGER)) return `${SCAN_ONLY_REASON}: the chain id is not a validated integer`;
  if (!isArmedExecutionChain(chainId)) return `${SCAN_ONLY_REASON}: chain ${chainId} is scan-only when armed (the shared signer has no L1 fee model for it)`;
  return null;
}

/**
 * Native USD (micro) per chain. `chainIds` is every chain this session touches: the armed chains AND the enabled scan
 * chains (MORPHO_CHAIN_ID / EULER_CHAIN_ID / FIREPIT_CHAIN_ID of each enabled engine). A chain's price is its own
 * HIDDEN_EDGES_NATIVE_USD_<chainId>. The un-suffixed HIDDEN_EDGES_NATIVE_USD prices one native token, so it is used
 * only when that whole set is ONE chain, and only for that chain. Any other chain without its own price has none
 * (null): a plan that needs it is refused, the armed start refuses to convert a USD floor with it, and no chain is
 * ever priced with another chain's value (HYPE on Base, ETH on 999). Prices of the listed chains are parsed eagerly
 * (a malformed value refuses the start); any other chain's is read on demand and a malformed one is null.
 */
export function nativeUsdResolver(env, chainIds) {
  // W68 round 3 follow-up: a per-chain key whose suffix is not the canonical decimal chain id (HIDDEN_EDGES_NATIVE_USD_08453,
  // _0x2105, _8453 ) is never read by the lookup below, so the owner's price would silently fall back to the global one:
  // refuse it instead
  for (const [k, v] of Object.entries(env ?? {})) {
    const m = /^HIDDEN_EDGES_NATIVE_USD_(.+)$/.exec(k);
    if (m && String(v ?? "").trim() !== "" && !(/^[1-9]\d{0,15}$/.test(m[1]) && Number.isSafeInteger(Number(m[1])))) {
      throw new LiveSignerError("CONFIG_INVALID", `${k.slice(0, 48)}: the suffix must be the decimal chain id with no leading zeros (e.g. HIDDEN_EDGES_NATIVE_USD_8453)`);
    }
  }
  const ids = [...new Set([...chainIds].filter((cid) => strictInt(cid, 1, Number.MAX_SAFE_INTEGER)))];
  const perChainEnv = { ...env, HIDDEN_EDGES_NATIVE_USD: "" };
  const single = ids.length === 1 ? ids[0] : null;
  const global = single === null ? null : nativeUsdMicroFromEnv(env, "HIDDEN_EDGES", null);
  const byChain = new Map(ids.map((cid) => [cid, nativeUsdMicroForChain(perChainEnv, "HIDDEN_EDGES", cid, null) ?? (cid === single ? global : null)]));
  return (cid) => {
    if (byChain.has(cid)) return byChain.get(cid);
    if (!strictInt(cid, 1, Number.MAX_SAFE_INTEGER)) return null;
    try {
      return nativeUsdMicroForChain(perChainEnv, "HIDDEN_EDGES", cid, null);
    } catch {
      return null;
    }
  };
}

/**
 * null when an Euler EOA plan on `chainId` may go to the signer, else the reason. On top of armedChainRefusal: only
 * chains whose L1 fee model is "L1" (no L1 data fee). An EVC.batch has no on-chain profit floor and its expected
 * profit is the scanner's static estimate, not bounded by the live checkLiquidation yield, so on a rollup a dust
 * liquidation can land under its L1 data fee and still be MINED_SUCCESS.
 */
export const EULER_ROLLUP_REASON = "EULER_ROLLUP_NO_PROFIT_FLOOR";
export function eulerChainRefusal(chainId) {
  const r = armedChainRefusal(chainId);
  if (r) return r;
  if (l1FeeModelOf(chainId) !== "L1") {
    return `${EULER_ROLLUP_REASON}: chain ${chainId} has an L1 data fee (${l1FeeModelOf(chainId)}) and an EVC.batch has no on-chain profit floor; Euler is armed only on L1-fee-free chains`;
  }
  return null;
}

/** The native gas token of a chain, for the fleet's gas telemetry. */
export const GAS_ASSET_BY_CHAIN = Object.freeze({ 999: "HYPE", 43114: "AVAX" });
export const gasAssetOf = (chainId) => GAS_ASSET_BY_CHAIN[chainId] ?? "ETH";

/** The live-config spec of evm_hidden_edges_bot: Morpho / Euler chains; V3 is required where Morpho routes exist. */
export function hiddenEdgesLiveSpec(env = {}) {
  const morphoChain = Number(env.MORPHO_CHAIN_ID || 1);
  const eulerChain = Number(env.EULER_CHAIN_ID || 1);
  const morphoRoutes = String(env.HIDDEN_EDGES_MORPHO_ROUTES_JSON ?? "").trim() !== "";
  return {
    botId: "evm_hidden_edges_bot",
    prefix: "HIDDEN_EDGES",
    armedKey: "HIDDEN_EDGES_LIVE_ARMED",
    defaultChainIds: [...new Set([morphoChain, eulerChain])],
    fallbackRpcUrls: (cid) => {
      if (cid === morphoChain && parseUrlList(env.MORPHO_RPC_URLS).length) return parseUrlList(env.MORPHO_RPC_URLS);
      if (cid === eulerChain && parseUrlList(env.EULER_RPC_URLS).length) return parseUrlList(env.EULER_RPC_URLS);
      return parseUrlList(env.HIDDEN_EDGES_RPC_URLS);
    },
    requiresV3: (cid) => morphoRoutes && cid === morphoChain,
    gasAsset: (cid) => gasAssetOf(cid),
  };
}

/** Parse both route tables once at startup (throws CONFIG_INVALID-style errors; never echoes values). */
export function loadHiddenEdgesRoutes(env) {
  return {
    morpho: parseRouteTable(env.HIDDEN_EDGES_MORPHO_ROUTES_JSON, "HIDDEN_EDGES_MORPHO_ROUTES_JSON"),
    euler: parseRouteTable(env.HIDDEN_EDGES_EULER_ROUTES_JSON, "HIDDEN_EDGES_EULER_ROUTES_JSON"),
  };
}

/** The 0x40-hex Euler sub-account of an owner (owner XOR id), identical to euler_evc_scanner.deriveEvcSubAccount. */
export function evcSubAccount(owner, id) {
  if (!isValidAddress(owner) || !Number.isSafeInteger(id) || id < 0 || id > 255) throw new LiveSignerError("EOA_INVALID", "bad EVC sub-account");
  return `0x${(BigInt(owner) ^ BigInt(id)).toString(16).padStart(40, "0")}`;
}

/** seizedAssets / repaidShares of a READY Morpho plan, decoded from its preLiquidate(...) calldata. */
export function decodePreLiquidateCalldata(calldata) {
  if (typeof calldata !== "string" || calldata.length < 10) throw new LiveSignerError("PLAN_INVALID", "plan has no preLiquidate calldata");
  const [borrower, seizedAssets, repaidShares] = abiDecode(PRELIQUIDATE_TYPES, `0x${calldata.slice(10)}`);
  return { borrower, seizedAssets, repaidShares };
}

const resolveNativeUsd = (nativeUsdMicro, chainId) => (typeof nativeUsdMicro === "function" ? nativeUsdMicro(chainId) : nativeUsdMicro);

const isUintScalar = (v) => typeof v === "bigint" ? v >= 0n : typeof v === "string" ? /^\d{1,78}$/.test(v) : strictInt(v, 0, Number.MAX_SAFE_INTEGER);
const absent = (v) => v === undefined || v === null;

/**
 * V3 executeMorphoPreLiq plans for READY Morpho plans that have an owner-verified unwind route for their market.
 * `chainId` is the chain the Morpho scan ran on (its RPC answered that chain id). The loan token and its decimals come
 * from the scanner's on-chain read and are what is bound; the route may only agree with them. Every route field is
 * taken as written: no array, string or boolean is coerced into a number.
 */
export function buildMorphoPreLiqPlans({ morphoPlans = [], routes, executorByChain, nativeUsdMicro = null, chainId: scanChainId = null }) {
  const plans = [];
  const skipped = [];
  const chainRefusal = armedChainRefusal(scanChainId);
  for (const p of morphoPlans) {
    if (!p || p.kind !== "MORPHO_PRELIQ_ALERT" || p.level !== "READY" || p.wouldExecute !== true) continue;
    const id = `morpho_preliq:${p.opportunityId}`;
    if (chainRefusal) {
      skipped.push({ id, reason: chainRefusal });
      continue;
    }
    const route = routes?.get(lc(p.marketId));
    if (!route) {
      skipped.push({ id, reason: "NO_UNWIND_ROUTE" });
      continue;
    }
    try {
      // The plan's facts (PreLiquidation contract, borrower, seize) were read on the Morpho scan chain, and the scanner
      // read the market's loan token and decimals on-chain: an owner route that names another chain, another loan token
      // or other decimals (a 10^12x profit misvaluation between 6 and 18) is refused, never sent in that form.
      if (route.chainId !== scanChainId) throw new LiveSignerError("ROUTE_CHAIN_MISMATCH", "route chainId is not the integer id of the Morpho scan chain");
      if (!isValidAddress(p.loanToken) || typeof route.loanToken !== "string" || lc(route.loanToken) !== lc(p.loanToken)) throw new LiveSignerError("LOAN_TOKEN_MISMATCH", "route loanToken is not the market's on-chain loan token");
      if (!strictInt(p.loanDecimals, 0, 36)) throw new LiveSignerError("LOAN_DECIMALS_MISMATCH", "the plan carries no on-chain loan token decimals");
      if (!absent(route.profitTokenDecimals) && route.profitTokenDecimals !== p.loanDecimals) {
        throw new LiveSignerError("LOAN_DECIMALS_MISMATCH", `route profitTokenDecimals is not the loan token's on-chain decimals (${p.loanDecimals})`);
      }
      // profitTokenIsNative makes the signer count raw loan-token units 1:1 as native wei, skipping decimals and price.
      // It is honoured only when the on-chain loan token IS the chain's wrapped native token; the route cannot assert it.
      const native = isWrappedNativeToken(scanChainId, p.loanToken);
      if (!absent(route.profitTokenIsNative) && typeof route.profitTokenIsNative !== "boolean") throw new LiveSignerError("ROUTES_INVALID", "route profitTokenIsNative must be true or false");
      if (route.profitTokenIsNative === true && !native) throw new LiveSignerError("PROFIT_TOKEN_NOT_NATIVE", "route says profitTokenIsNative but the loan token is not this chain's wrapped native token");
      if (!absent(route.profitTokenPriceUsd) && typeof route.profitTokenPriceUsd !== "string") throw new LiveSignerError("ROUTES_INVALID", "route profitTokenPriceUsd must be a decimal string");
      for (const k of ["minProfit", "profitTokenPriceUsdMicro", "expectedProfitWei"]) {
        if (!absent(route[k]) && !isUintScalar(route[k])) throw new LiveSignerError("ROUTES_INVALID", `route ${k} must be an unsigned integer (digits, never a list or a fraction)`);
      }
      const executor = executorByChain.get(scanChainId);
      if (!executor) throw new LiveSignerError("PLAN_INVALID", `no V3 executor on chain ${scanChainId}`);
      const { borrower, seizedAssets } = decodePreLiquidateCalldata(p.calldata);
      if (lc(borrower) !== lc(p.borrower)) throw new LiveSignerError("PLAN_INVALID", "calldata borrower differs from the plan");
      const chainNativeUsd = resolveNativeUsd(nativeUsdMicro, scanChainId);
      const { chainId, binding, expectedProfitWei } = bindV3Route({
        ...route, path: "MORPHO_PRELIQ", chainId: scanChainId, loanToken: lc(p.loanToken), profitTokenDecimals: p.loanDecimals, profitTokenIsNative: native,
      }, {
        executor,
        overrides: { preLiquidation: p.target, borrower, seizedAssets, repaidShares: 0n },
        nativeUsdMicro: chainNativeUsd,
      });
      // W68 round 4: the signer gates and bids on expectedProfitWei and deducts the landed gas (and any rollup fee)
      // itself, so it is handed the profit BEFORE gas (still net of the swap and the flash fee). The scanner's
      // net-after-gas figure would be charged gas twice (a plan near the floor refused, or under-bid); it travels only
      // as rankProfitWei (the signer's best-first order). A plan without a before-gas figure keeps its net (refuses
      // conservatively, never over-bids).
      const pos = (v) => (typeof v === "bigint" && v > 0n ? v : null);
      const toWei = (usd) => (pos(usd) === null ? null : usdMicroToWei(usd, chainNativeUsd));
      // W67-MAX: an exact flash-sized figure (wei) outranks every estimate, so a thin-pool partial repay never outranks a
      // deeper opportunity on its linear full-repay figure.
      const sizedNetWei = pos(p.expectedNetProfitWei);
      const sizedGrossWei = sizedNetWei === null ? null : pos(p.expectedGrossProfitWei);
      const grossWei = sizedGrossWei ?? (sizedNetWei === null ? expectedProfitWei ?? toWei(p.expectedGrossUsdMicro) : null);
      const netWei = sizedNetWei ?? toWei(p.expectedNetUsdMicro);
      // W68 round 7: the head block the scan forecast this plan from; the signer never simulates it against an older one.
      // W69 r2: a quorum scan's newest head (freshBlock) is the floor when higher: a lagging scan provider moves the
      // pinned state a block back, never the head the signer simulates and signs on
      const scanHead = maxBlock(p.forecast?.headBlock, p.freshBlock);
      plans.push({
        id, source: "morpho_preliq", chainId, kind: "V3", to: executor, data: binding.data, value: 0n, v3: binding,
        expectedProfitWei: grossWei ?? netWei ?? expectedProfitWei,
        ...(netWei !== null ? { rankProfitWei: netWei } : {}),
        ...(typeof scanHead === "bigint" && scanHead > 0n ? { minBlockNumber: scanHead } : {}),
        // W69: the quorum scan's pin (block number + hash), proven canonical on the signer plane before signing
        ...(typeof p.pricedAtBlock === "bigint" || typeof scanHead === "bigint" ? { pricedAtBlock: typeof p.pricedAtBlock === "bigint" ? p.pricedAtBlock : scanHead } : {}),
        ...(typeof p.pricedAtBlockHash === "string" ? { pricedAtBlockHash: lc(p.pricedAtBlockHash) } : {}),
      });
    } catch (err) {
      skipped.push({ id, reason: `${err?.code || "PLAN_INVALID"}: ${String(err?.message ?? "").slice(0, 120)}` });
    }
  }
  return { plans, skipped };
}

function resolvePlaceholder(v, ctx) {
  if (typeof v !== "string" || !v.startsWith("$")) return v;
  if (v === "$LIQUIDATOR") return ctx.liquidator;
  if (v === "$OWNER") return ctx.owner;
  if (v === "$LIABILITY_VAULT") return ctx.liabilityVault;
  if (v === "$EVC") return ctx.evc;
  if (v === "$ZERO") return ZERO_ADDRESS;
  const m = /^\$COLLATERAL_(\d{1,2})$/.exec(v);
  if (m && ctx.collaterals[Number(m[1])]) return ctx.collaterals[Number(m[1])];
  throw new LiveSignerError("ROUTES_INVALID", `unknown placeholder ${v.slice(0, 24)}`);
}

/** Owner unwind items -> EVC BatchItems. Kinds: raw, verifyDebtMax, disableController, repayWithShares. */
export function buildEulerUnwindItems(items, ctx) {
  if (!Array.isArray(items) || items.length === 0) throw new LiveSignerError("ROUTES_INVALID", "the Euler route needs unwind items");
  let verifiedAt = -1;
  const out = items.map((raw, i) => {
    const it = Object.fromEntries(Object.entries(raw ?? {}).map(([k, v]) => [k, resolvePlaceholder(v, ctx)]));
    const kind = String(it.kind ?? "raw");
    if (kind === "raw") {
      if (!isValidAddress(it.targetContract)) throw new LiveSignerError("ROUTES_INVALID", `item ${i}: targetContract must be a valid non-zero address`);
      if (lc(it.targetContract) === lc(ctx.evc)) throw new LiveSignerError("ROUTES_INVALID", `item ${i}: raw items may not call the EVC itself`);
      // EthereumVaultConnector.sol only allows onBehalfOfAccount == address(0) on EVC self-calls; external targets revert EVC_NotAuthorized().
      const onBehalf = it.onBehalfOfAccount !== undefined && it.onBehalfOfAccount !== null && it.onBehalfOfAccount !== ""
        ? it.onBehalfOfAccount
        : ctx.liquidator;
      if (!isValidAddress(onBehalf)) {
        throw new LiveSignerError("ROUTES_INVALID", `item ${i}: external raw target requires a non-zero onBehalfOfAccount (never ZERO_ADDRESS)`);
      }
      // GPT review: the live signer admits external items only on behalf of the liquidator sub-account
      if (lc(onBehalf) !== lc(ctx.liquidator)) throw new LiveSignerError("ROUTES_INVALID", `item ${i}: onBehalfOfAccount must be the liquidator sub-account`);
      return { targetContract: lc(it.targetContract), onBehalfOfAccount: lc(onBehalf), value: BigInt(it.value ?? 0), data: it.data };
    }
    if (kind === "verifyDebtMax") {
      if (!isValidAddress(it.verifier)) throw new LiveSignerError("ROUTES_INVALID", `item ${i}: verifyDebtMax verifier must be a valid non-zero address`);
      if (lc(it.verifier) === lc(ctx.evc)) throw new LiveSignerError("ROUTES_INVALID", `item ${i}: verifyDebtMax verifier may not be the EVC itself`);
      if (lc(it.vault) !== lc(ctx.liabilityVault) || lc(it.account) !== lc(ctx.liquidator)) {
        throw new LiveSignerError("ROUTES_INVALID", `item ${i}: verifyDebtMax must check the liability vault and the liquidator`);
      }
      if (BigInt(it.amountMax ?? 0) !== 0n) throw new LiveSignerError("ROUTES_INVALID", `item ${i}: verifyDebtMax amountMax must be 0 (no residual debt)`);
      const onBehalf = it.onBehalfOfAccount !== undefined && it.onBehalfOfAccount !== null && it.onBehalfOfAccount !== ""
        ? it.onBehalfOfAccount
        : ctx.liquidator;
      if (!isValidAddress(onBehalf)) {
        throw new LiveSignerError("ROUTES_INVALID", `item ${i}: verifyDebtMax requires a non-zero onBehalfOfAccount (never ZERO_ADDRESS)`);
      }
      if (lc(onBehalf) !== lc(ctx.liquidator)) throw new LiveSignerError("ROUTES_INVALID", `item ${i}: onBehalfOfAccount must be the liquidator sub-account`);
      verifiedAt = i;
      const deadline = BigInt(Math.floor(ctx.nowMs / 1000) + Number(it.deadlineSecs ?? 120));
      return { targetContract: lc(it.verifier), onBehalfOfAccount: lc(onBehalf), value: 0n, data: encodeVerifyDebtMax({ vault: it.vault, account: it.account, amountMax: 0n, deadline }) };
    }
    if ((kind === "disableController" || kind === "repayWithShares") && lc(it.vault ?? ctx.liabilityVault) !== lc(ctx.liabilityVault)) {
      throw new LiveSignerError("ROUTES_INVALID", `item ${i}: ${kind} must target this route's liability vault`);
    }
    if (kind === "disableController") {
      return { targetContract: ctx.liabilityVault, onBehalfOfAccount: ctx.liquidator, value: 0n, data: encodeEvkDisableController() };
    }
    if (kind === "repayWithShares") {
      if (lc(it.receiver ?? ctx.liquidator) !== lc(ctx.liquidator)) throw new LiveSignerError("ROUTES_INVALID", `item ${i}: repayWithShares repays only the liquidator's own debt`);
      return { targetContract: ctx.liabilityVault, onBehalfOfAccount: ctx.liquidator, value: 0n, data: encodeEvkRepayWithShares({ amount: BigInt(it.amount), receiver: ctx.liquidator }) };
    }
    throw new LiveSignerError("ROUTES_INVALID", `item ${i}: unknown unwind kind ${kind.slice(0, 24)}`);
  });
  if (verifiedAt !== items.length - 1) throw new LiveSignerError("ROUTES_INVALID", "the Euler unwind must END with verifyDebtMax(liabilityVault, liquidator, 0, deadline)");
  return out;
}

/**
 * Bounded, deterministic cool-down of Euler plans whose whole-batch simulation reverted in the signer
 * (outcome SIMULATION_FAILED). A reverting plan keeps its top rank every cycle (the scanner still sees the same
 * opportunity), so without this it would take a signer slot every cycle and starve the healthy plans ranked below it.
 * After its n-th consecutive revert a plan sits out min(2^n, maxCycles) cycles before it is read again; a broadcast
 * clears it. At most `maxEntries` plans are remembered: when full, the entry that cools down first is dropped (ties by
 * id), so memory is bounded and the order never depends on time or insertion.
 */
export const SIM_REVERT_COOLDOWN_MAX_CYCLES = 64;
export const SIM_REVERT_COOLDOWN_MAX_ENTRIES = 1_024;
/**
 * W68 round 9: signer SIMULATION_FAILED reasons that say the read endpoints failed, not the plan: no endpoint answered
 * the simulation (REVERTED_TRANSPORT) or the V3 probe (PROBE_REVERT_UNDECODED_TRANSPORT), or the estimate came from an
 * endpoint off the accepted head block (ESTIMATE_BLOCK_MISMATCH*). They never cool a plan down.
 */
export const isTransportSimReason = (reason) => reason === "REVERTED_TRANSPORT" || reason === "PROBE_REVERT_UNDECODED_TRANSPORT"
  || (typeof reason === "string" && reason.startsWith("ESTIMATE_BLOCK_MISMATCH"));
export function createSimRevertCooldown({ maxCycles = SIM_REVERT_COOLDOWN_MAX_CYCLES, maxEntries = SIM_REVERT_COOLDOWN_MAX_ENTRIES } = {}) {
  const entries = new Map(); // id -> { strikes, until }
  return {
    /** null when the plan may be read this cycle, else the reason it sits out. */
    reasonFor(id, cycle) {
      const e = entries.get(id);
      return e && cycle < e.until ? `the batch simulation reverted ${e.strikes} time(s) in a row; next read at cycle ${e.until}` : null;
    },
    /**
     * Record one cycle's signer results (only euler_evc plans count). `keys` (optional, from buildEulerEvcPlans'
     * cooldownKeys) maps a plan id to its cool-down key (the plan id plus its collateral set), so a plan whose
     * collateral legs changed is a new plan and is read again. A transport outage (isTransportSimReason, e.g.
     * REVERTED_TRANSPORT: no endpoint answered the simulation) says nothing about the plan and does not count.
     */
    record(results, cycle, keys = null) {
      for (const r of Array.isArray(results) ? results : []) {
        if (!r || r.source !== "euler_evc" || typeof r.id !== "string") continue;
        const key = (keys instanceof Map ? keys.get(r.id) : null) ?? r.id;
        if (r.outcome === "BROADCAST") {
          entries.delete(key);
          continue;
        }
        if (r.outcome !== "SIMULATION_FAILED" || isTransportSimReason(r.reason)) continue;
        const strikes = Math.min((entries.get(key)?.strikes ?? 0) + 1, 30);
        entries.delete(key);
        if (entries.size >= maxEntries) {
          let drop = null;
          for (const [k, v] of entries) if (drop === null || v.until < drop[1].until || (v.until === drop[1].until && k < drop[0])) drop = [k, v];
          entries.delete(drop[0]);
        }
        entries.set(key, { strikes, until: cycle + 1 + Math.min(2 ** strikes, maxCycles) });
      }
    },
    get size() {
      return entries.size;
    },
  };
}

const SEL_BALANCE_OF = functionSelector("balanceOf(address)");

export const EULER_PROFIT_ACCOUNTS = Object.freeze(["$OWNER", "$LIQUIDATOR"]);

/**
 * Which account an Euler route's surplus lands in (W68 round 3, P1-1): route `profitAccount` is "$OWNER" (the signer
 * EOA) or "$LIQUIDATOR" (the EVC sub-account owner XOR EULER_LIQUIDATOR_SUB_ID). A sub-account other than 0 is an
 * address with no key: only EVC-aware vault shares held there can be moved by the owner (through the EVC), a plain
 * ERC-20 (USDC, WETH...) sent there is stuck. So "$LIQUIDATOR" is accepted for a plain token only when the sub-account
 * IS the owner (id 0); a route vault (the liability vault or a listed collateral) may use either. Default: "$LIQUIDATOR"
 * for a route vault's shares, "$OWNER" for every plain ERC-20.
 */
export function eulerProfitAccount(route, { liquidator, owner, liabilityVault = null }) {
  const token = lc(route?.profitToken);
  const vaults = new Set([lc(liabilityVault), ...(Array.isArray(route?.collaterals) ? route.collaterals : []).map(lc)].filter((v) => isValidAddress(v)));
  const isRouteVault = vaults.has(token);
  const raw = route?.profitAccount;
  if (!absent(raw) && !EULER_PROFIT_ACCOUNTS.includes(raw)) throw new LiveSignerError("ROUTES_INVALID", 'route profitAccount must be "$OWNER" or "$LIQUIDATOR"');
  const which = absent(raw) ? (isRouteVault ? "$LIQUIDATOR" : "$OWNER") : raw;
  if (which === "$OWNER") return lc(owner);
  if (!isRouteVault && lc(liquidator) !== lc(owner)) {
    throw new LiveSignerError("ROUTES_INVALID", "PROFIT_ACCOUNT_UNSPENDABLE: a plain ERC-20 profitToken cannot be left in a liquidator sub-account other than 0 (no key spends it); use profitAccount \"$OWNER\"");
  }
  return lc(liquidator);
}

/**
 * The realised-reward probe of an Euler plan (W67 KEEPERS-A-2 form, read by the signer at the receipt block and the
 * block before): balanceOf(profit account, see eulerProfitAccount) of the route's `profitToken`, the token the unwind
 * leaves the surplus in, valued in native wei. The chain's wrapped native token counts 1:1; any other token needs
 * `profitTokenDecimals` (an integer in [0, 36]) and `profitTokenPriceUsd` (a decimal string) and the chain's native
 * price: wei = delta x priceMicro x 1e18 / (10^decimals x nativeUsdMicro). Required: a route without one is refused
 * (NO_REALIZED_PROBE), so every mined Euler batch that delivered less than its gas is charged to the breaker as
 * SUCCESS_NET_LOSS. The native-currency sentinel (0xeeee...) has no balanceOf and is refused; the runner checks at
 * session open that every route's profitToken answers balanceOf. The probe is `chargeUnknown`: a reading the signer
 * cannot take is charged as the whole gas, so a mis-targeted probe fails toward the breaker, never past it.
 */
export function eulerRealizedProbe(route, { chainId, liquidator, owner = liquidator, liabilityVault = null, nativeUsdMicro }) {
  const token = route?.profitToken;
  if (absent(token)) throw new LiveSignerError("NO_REALIZED_PROBE", "the Euler route needs profitToken (the token its unwind leaves the surplus in)");
  if (!isValidAddress(token)) throw new LiveSignerError("ROUTES_INVALID", "route profitToken must be a valid non-zero address");
  if (lc(token) === NATIVE) throw new LiveSignerError("ROUTES_INVALID", "route profitToken may not be the native-currency sentinel (it has no balanceOf); name the ERC-20 the unwind leaves");
  const account = eulerProfitAccount(route, { liquidator, owner, liabilityVault });
  const data = `${SEL_BALANCE_OF}${account.replace(/^0x/, "").padStart(64, "0")}`;
  if (isWrappedNativeToken(chainId, token)) return { to: lc(token), data, scaleNum: 1n, scaleDen: 1n, chargeUnknown: true };
  if (!strictInt(route.profitTokenDecimals, 0, 36)) throw new LiveSignerError("ROUTES_INVALID", "route profitTokenDecimals must be an integer in [0, 36]");
  if (typeof route.profitTokenPriceUsd !== "string") throw new LiveSignerError("ROUTES_INVALID", "route profitTokenPriceUsd must be a decimal string");
  const priceMicro = parseDecimalToScaled("profitTokenPriceUsd", route.profitTokenPriceUsd, 6);
  if (typeof priceMicro !== "bigint" || priceMicro <= 0n) throw new LiveSignerError("ROUTES_INVALID", "route profitTokenPriceUsd must be > 0");
  if (typeof nativeUsdMicro !== "bigint" || nativeUsdMicro <= 0n) throw new LiveSignerError("NO_NATIVE_PRICE", "the realized probe needs this chain's native USD price");
  return { to: lc(token), data, scaleNum: priceMicro * 10n ** 18n, scaleDen: 10n ** BigInt(route.profitTokenDecimals) * nativeUsdMicro, chargeUnknown: true };
}

/**
 * Session-open check (W68 round 3, P1-1): every Euler route that names a profitToken must name a contract that answers
 * balanceOf(profit account) with one uint256 word on the armed Euler chain. A codeless address (an EOA, a typo, the
 * native sentinel) answers "0x", which the signer could never read: the armed start is refused instead. Returns the
 * problems (empty when every route answers); routes without profitToken are left to the per-plan NO_REALIZED_PROBE.
 * W69 (`probes`: one read client per signer URL, tagged with its provider): eth_getCode AND balanceOf are asked of
 * every probe in parallel; one probe that sees no code or no word is a problem (PROFIT_TOKEN_NO_CODE), and fewer than
 * 2 distinct providers that see both is no proof (rethrown as unreadable: the start fails RPC_UNAVAILABLE, retried).
 */
export async function eulerProfitTokenProblems({ routes, chainId, ethCall, probes = null, signerAddress, liquidatorSubAccountId }) {
  const problems = [];
  const liquidator = evcSubAccount(signerAddress, liquidatorSubAccountId);
  for (const [vault, route] of routes ?? new Map()) {
    if (absent(route?.profitToken)) continue;
    const where = `HIDDEN_EDGES_EULER_ROUTES_JSON.${vault.slice(0, 42)}`;
    try {
      if (!isValidAddress(route.profitToken)) throw new LiveSignerError("ROUTES_INVALID", "profitToken must be a valid non-zero address");
      if (lc(route.profitToken) === NATIVE) throw new LiveSignerError("ROUTES_INVALID", "profitToken may not be the native-currency sentinel");
      const account = eulerProfitAccount(route, { liquidator, owner: signerAddress, liabilityVault: vault });
      const call = { to: route.profitToken, data: `${SEL_BALANCE_OF}${account.replace(/^0x/, "").padStart(64, "0")}` };
      const word = (ret) => typeof ret === "string" && /^0x[0-9a-fA-F]{64}$/.test(ret);
      if (Array.isArray(probes)) {
        // (session open, not the hot path: a probe whose read fails is asked once more before it counts as no answer)
        const ask = (p, method, params) => askOnce(p, method, params).catch(() => askOnce(p, method, params));
        // r2: eth_getCode and balanceOf are judged apart: one well-formed "no" (no code, no word, a revert) refuses
        // whatever the other read did (a no-code answer next to a timed-out balanceOf is still a no)
        const got = await Promise.allSettled(probes.map(async (p) => {
          const [code, ret] = await Promise.allSettled([ask(p, "eth_getCode", [lc(route.profitToken), "latest"]), ask(p, "eth_call", [call, "latest"])]);
          const codeNo = code.status === "fulfilled" && !(typeof code.value === "string" && /^0x([0-9a-fA-F]{2})+$/.test(code.value));
          const retNo = ret.status === "fulfilled" ? !word(ret.value) : isRevertAnswer(ret.reason);
          if (codeNo || retNo) return { provider: p.provider ?? null, ok: false };
          if (code.status === "rejected") throw code.reason;
          if (ret.status === "rejected") throw ret.reason;
          return { provider: p.provider ?? null, ok: true };
        }));
        const answers = got.filter((g) => g.status === "fulfilled").map((g) => g.value);
        if (answers.some((a) => !a.ok)) throw new LiveSignerError("PROFIT_TOKEN_NO_CODE", "a signer provider sees no contract code or no balanceOf word at profitToken");
        const seen = new Set(answers.map((a) => a.provider).filter(Boolean));
        if (seen.size < 2) throw Object.assign(new LiveSignerError("PROFIT_TOKEN_UNCONFIRMED", `profitToken proven by ${seen.size} distinct signer provider(s), 2 required`), { transport: true });
      } else if (!word(await ethCall(chainId, call))) {
        throw new LiveSignerError("PROFIT_TOKEN_NO_CODE", "profitToken did not answer balanceOf with one uint256 word (no contract at that address?)");
      }
    } catch (err) {
      // W68 round 4 (P2-3): an endpoint that could not answer (transport, or a provider error on every endpoint) says
      // nothing about the route: rethrown so the start fails as RPC_UNAVAILABLE, never CONFIG_INVALID
      if (err?.transport === true || err?.provider === true) throw err;
      const msg = String(err?.message ?? "");
      problems.push(`${where}: ${(err instanceof LiveSignerError ? msg : `PROFIT_TOKEN_UNREADABLE: ${msg}`).slice(0, 200)}`);
    }
  }
  return problems;
}

const collateralVaultsOf = (plan) => [...new Set((plan.steps ?? []).filter((s) => s?.op === "Vault.liquidate").map((s) => lc(s.collateral)))];

export const EULER_READS_IN_FLIGHT = 8;

/**
 * Direct-EOA EVC.batch plans for executable Euler batch plans. `ethCall(chainId, { to, data })` reads the vault's
 * checkLiquidation (fresh maxRepay / maxYield); minYield = maxYield x minYieldBps / 10000. `chainId` is the chain the
 * Euler scan ran on.
 *
 * Plans are taken best expected net first and their reads are bounded: at most EULER_READS_IN_FLIGHT eth_calls at a
 * time, and with `maxPlans` (the signer's per-cycle cut) reading stops once that many plans are built, so a burst of
 * small plans can neither rate-limit the read of the best one nor spend reads on plans the signer would defer.
 *
 * `cooldown(id)` (optional) returns a reason when a plan sits out this cycle (createSimRevertCooldown): such a plan is
 * skipped before any read, so it takes no slot of the cut and the next best plan is read in its place.
 *
 * Block consistency (W68 round 7): every checkLiquidation read is pinned to `scanBlock`, the head block the Euler scan
 * ran at (ethCall(chainId, call, { blockTag: scanBlock, pinned: true })): all legs read one block, and any error answer
 * is final for that plan (no shape-based failover, so a revert can never move the signer's read endpoint to a lagging
 * one). Each plan carries minBlockNumber = scanBlock: the signer never simulates or signs it against an older head
 * (W69 r2: or the quorum scan's newest head `freshBlock` when that is higher).
 * Without a positive BigInt scanBlock every plan is refused (NO_SCAN_BLOCK) before any read.
 * W69: with `scanBlockHash` (the quorum scan's pin) every read also names that hash ({ blockHash }) and each plan
 * carries pricedAtBlock / pricedAtBlockHash for the armed boundary's canonical-block proof.
 */
export async function buildEulerEvcPlans({ eulerPlans = [], routes, evc, chainId, signerAddress, liquidatorSubAccountId, ethCall, nowMs, nativeUsdMicro, maxPlans = null, cooldown = null, scanBlock = null, scanBlockHash = null, freshBlock = null }) {
  const plans = [];
  const skipped = [];
  const fail = (id, err) => skipped.push({ id, reason: `${err?.code || "PLAN_INVALID"}: ${String(err?.message ?? "").slice(0, 120)}` });
  const chainRefusal = eulerChainRefusal(chainId);
  const scanBlockOk = typeof scanBlock === "bigint" && scanBlock > 0n;
  const netOf = (p) => (typeof p.expectedNetUsdMicro === "bigint" ? p.expectedNetUsdMicro : 0n);
  // 1. everything that needs no RPC, best expected net first (a stable sort: equal nets keep the scanner's order)
  const ready = [];
  const candidates = eulerPlans.filter((p) => p && p.kind === "EULER_EVC_BATCH_PLAN" && p.wouldExecute === true)
    .sort((a, b) => (netOf(b) > netOf(a) ? 1 : netOf(b) < netOf(a) ? -1 : 0));
  const cooldownKeys = new Map();
  for (const p of candidates) {
    const id = `euler_evc:${p.opportunityId}`;
    if (chainRefusal) {
      skipped.push({ id, reason: chainRefusal });
      continue;
    }
    // cool-down identity: the plan (liability vault + violator sub-account, via the id) and its exact collateral set
    const coolKey = `${id}|${[...collateralVaultsOf(p)].sort().join(",")}`;
    const cooling = typeof cooldown === "function" ? cooldown(coolKey) : null;
    if (cooling) {
      skipped.push({ id, reason: `SIM_REVERT_COOLDOWN: ${String(cooling).slice(0, 120)}` });
      continue;
    }
    try {
      if (!isValidAddress(evc)) throw new LiveSignerError("PLAN_INVALID", "EULER_EVC is not configured");
      const liquidator = evcSubAccount(signerAddress, liquidatorSubAccountId);
      if (lc(p.liquidatorSubAccount) !== lc(liquidator)) throw new LiveSignerError("LIQUIDATOR_OWNER_NOT_SIGNER", "EULER_LIQUIDATOR_OWNER must be the live signer");
      const route = routes?.get(lc(p.vault));
      if (!route) throw new LiveSignerError("NO_UNWIND_ROUTE", "no HIDDEN_EDGES_EULER_ROUTES_JSON entry for this liability vault");
      if (!absent(route.chainId) && route.chainId !== chainId) throw new LiveSignerError("PLAN_INVALID", "route chainId is not the integer id of the Euler chain");
      const chainNativeUsd = resolveNativeUsd(nativeUsdMicro, chainId);
      // W68 round 5 (P2): like Morpho, the signer gates on the profit BEFORE gas (net of the DEX unwind and the flash
      // fee) and deducts the landed gas itself; the after-gas net only orders the plans (rankProfitWei). A plan with
      // no before-gas figure keeps its net (refuses conservatively, never over-states).
      const netWei = typeof p.expectedNetUsdMicro === "bigint" ? usdMicroToWei(p.expectedNetUsdMicro, chainNativeUsd) : null;
      const grossWei = typeof p.expectedGrossUsdMicro === "bigint" ? usdMicroToWei(p.expectedGrossUsdMicro, chainNativeUsd) : null;
      const expectedProfitWei = grossWei !== null && netWei !== null && grossWei > netWei ? grossWei : netWei;
      if (expectedProfitWei === null) throw new LiveSignerError("NO_NATIVE_PRICE", "EOA Euler plans need HIDDEN_EDGES_NATIVE_USD to price the expected profit");
      const collaterals = collateralVaultsOf(p);
      if (!collaterals.length) throw new LiveSignerError("PLAN_INVALID", "no collateral legs");
      // W67 review: the signer only enables / seizes collaterals the route lists, so never build a plan it would refuse
      const listed = new Set((Array.isArray(route.collaterals) ? route.collaterals : []).map(lc));
      if (collaterals.some((c) => !listed.has(c))) throw new LiveSignerError("COLLATERAL_NOT_LISTED", "a collateral leg is not in this route's collaterals");
      if (!absent(route.minYieldBps) && !strictInt(route.minYieldBps, 1, 10_000)) throw new LiveSignerError("ROUTES_INVALID", "minYieldBps must be an integer in (0, 10000]");
      const realizedProbe = eulerRealizedProbe(route, { chainId, liquidator, owner: signerAddress, liabilityVault: p.vault, nativeUsdMicro: chainNativeUsd });
      // W68 round 7: the last step-1 check, still before any read (checkLiquidation is pinned to this block)
      if (!scanBlockOk) throw new LiveSignerError("NO_SCAN_BLOCK", "the Euler scan head block is required to pin checkLiquidation (nothing was read)");
      ready.push({ p, id, coolKey, route, liquidator, collaterals, expectedProfitWei, rankProfitWei: netWei, realizedProbe, minYieldBps: BigInt(route.minYieldBps ?? 9_950) });
    } catch (err) {
      fail(id, err);
    }
  }
  // 2. checkLiquidation per leg, in rank order, a bounded wave at a time, until `maxPlans` plans are built
  const want = strictInt(maxPlans, 1, 1_000) ? maxPlans : ready.length;
  let next = 0;
  while (plans.length < want && next < ready.length) {
    const wave = ready.slice(next, next + (want - plans.length));
    next += wave.length;
    const legs = await mapLimit(wave.flatMap((r, i) => r.collaterals.map((c) => ({ r, i, c }))), EULER_READS_IN_FLIGHT, async ({ r, i, c }) => {
      try {
        const ret = await ethCall(chainId, { to: r.p.vault, data: encodeFunctionCall(CHECK_LIQUIDATION_SIG, [r.liquidator, r.p.violator, c]) }, { blockTag: scanBlock, pinned: true, ...(scanBlockHash ? { blockHash: scanBlockHash } : {}) });
        const [maxRepay, maxYield] = abiDecode(["uint256", "uint256"], ret);
        if (maxRepay === 0n || maxYield === 0n) throw new LiveSignerError("NOT_LIQUIDATABLE", "checkLiquidation reports nothing to repay");
        return { i, leg: { collateral: c, maxRepay, minYield: (maxYield * r.minYieldBps) / 10_000n } };
      } catch (err) {
        return { i, err };
      }
    });
    wave.forEach((r, i) => {
      const mine = legs.filter((l) => l.i === i);
      try {
        const bad = mine.find((l) => l.err);
        if (bad) throw bad.err;
        const { p, liquidator, collaterals } = r;
        const ctx = { liquidator, owner: lc(signerAddress), liabilityVault: lc(p.vault), evc: lc(evc), collaterals, nowMs };
        const items = [
          { targetContract: evc, onBehalfOfAccount: ZERO_ADDRESS, value: 0n, data: encodeEvcEnableController({ account: liquidator, vault: p.vault }) },
          ...collaterals.map((c) => ({ targetContract: evc, onBehalfOfAccount: ZERO_ADDRESS, value: 0n, data: encodeEvcEnableCollateral({ account: liquidator, vault: c }) })),
          ...mine.map(({ leg: l }) => ({ targetContract: p.vault, onBehalfOfAccount: liquidator, value: 0n, data: encodeEvkLiquidate({ violator: p.violator, collateral: l.collateral, repayAssets: l.maxRepay, minYieldBalance: l.minYield }) })),
          ...buildEulerUnwindItems(r.route.items, ctx),
        ];
        plans.push({
          id: r.id, source: "euler_evc", chainId, kind: "EOA", to: lc(evc), data: encodeEvcBatch(items, { evcAddress: evc }), value: 0n,
          expectedProfitWei: r.expectedProfitWei, rankProfitWei: r.rankProfitWei, realizedProbe: r.realizedProbe, minBlockNumber: maxBlock(scanBlock, freshBlock),
          ...(scanBlockHash ? { pricedAtBlock: scanBlock, pricedAtBlockHash: lc(scanBlockHash) } : {}),
        });
        cooldownKeys.set(r.id, r.coolKey);
      } catch (err) {
        fail(r.id, err);
      }
    });
  }
  for (const r of ready.slice(next)) skipped.push({ id: r.id, reason: "MAX_PLANS_PER_CYCLE: not read this cycle, better plans fill the signer's per-cycle cut" });
  return { plans, skipped, cooldownKeys };
}
