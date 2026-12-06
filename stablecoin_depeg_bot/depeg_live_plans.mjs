/**
 * APEX Wave 58 PR-B8 (Lane B) — stablecoin_depeg_bot live plans through ApexAtomicFlashExecutorV3:
 *   Sky LitePSM / Curve StableSwap-NG / CLMM par arbitrage -> executeBatchSteps (direct, callback-free PSM / Curve /
 *   Fluid calls) or executeFlashSteps (0 bp Morpho / Balancer / Euler flash, or Aave).
 * The scanner finds and sizes the dislocation; the on-chain route is an owner-verified template keyed by opportunityId
 * in STABLE_DEPEG_EXECUTION_ROUTES_JSON ("amount": "FROM_PLAN" takes the scanner's optimal flash size through a
 * per-route `flashUsdMicroToRaw` scale). Only plans the gate ACCEPTED (never a hard knife-catch on a broken peg) reach
 * the signer: the atomic-route gate for FLASH_STEPS / BATCH_STEPS routes, the redemption / par-arb gate otherwise; the
 * executor enforces minProfit > 0 atomically.
 */

import { bindV3Route, buildStepsFromTemplate, parseRouteTable, usdMicroToWei } from "../keepers_evm/executor_v3_encoder.mjs";
import { LiveSignerError, parseUrlList } from "../keepers_evm/evm_live_signer.mjs";
import { isForbiddenTokenAddress } from "./redemption_par_arb_gate.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
const TOKEN_ADDRESS_RE = /^0x[0-9a-f]{40}$/;
const ZERO_ADDRESS = "0x0000000000000000000000000000000000000000";
export const DEPEG_LIVE_PATHS = Object.freeze(new Set(["FLASH_STEPS", "BATCH_STEPS"]));
const CHAIN_RPC_ENV = Object.freeze({ 1: "STABLE_DEPEG_ETH_RPC_URLS", 999: "STABLE_DEPEG_HYPEREVM_RPC_URLS", 43114: "STABLE_DEPEG_AVAX_RPC_URLS", 196: "STABLE_DEPEG_XLAYER_RPC_URLS", 8453: "STABLE_DEPEG_BASE_RPC_URLS", 9745: "STABLE_DEPEG_PLASMA_RPC_URLS" });

export function depegLiveSpec(env = {}) {
  return {
    botId: "stablecoin_depeg_bot",
    prefix: "STABLE_DEPEG",
    armedKey: "STABLE_DEPEG_LIVE_ARMED",
    defaultChainIds: [1],
    fallbackRpcUrls: (cid) => {
      const own = parseUrlList(env[CHAIN_RPC_ENV[cid]]);
      if (own.length) return own;
      return cid === 1 ? parseUrlList(env.STABLE_DEPEG_RPC_URLS) : [];
    },
    requiresV3: () => true,
    gasAsset: (cid) => (cid === 999 ? "HYPE" : cid === 43114 ? "AVAX" : cid === 196 ? "OKB" : cid === 9745 ? "XPL" : "ETH"),
  };
}

/**
 * R-118 / KEEPERS-B-2: classify by the bound route, not the scanner kind. A V3 executeFlashSteps / executeBatchSteps
 * route is one atomic transaction whose minProfit (> 0, enforced by bindV3Route) and no-balance-decrease checks run on
 * chain, so it ends flat plus profit and never holds depeg inventory.
 */
export function isAtomicDepegRoute(route) {
  return Boolean(route) && DEPEG_LIVE_PATHS.has(String(route.path));
}

export function loadDepegRoutes(env) {
  return parseRouteTable(env.STABLE_DEPEG_EXECUTION_ROUTES_JSON, "STABLE_DEPEG_EXECUTION_ROUTES_JSON");
}

const resolveNativeUsd = (nativeUsdMicro, chainId) => (typeof nativeUsdMicro === "function" ? nativeUsdMicro(chainId) : nativeUsdMicro);

/**
 * Optional operator allowlist STABLE_DEPEG_TOKEN_ALLOWLIST_JSON = {"<chainId>": ["0x...", ...]}: the redeemable stables
 * (and any wrapped native / vault share a route passes through) this bot may touch on each chain. Unset -> null (only
 * the forbidden-address set applies). Set -> Map(chainId -> Set(lower-case address)); a chain it does not name allows
 * nothing. Malformed JSON, a bad chain id / address, or a forbidden token on the list refuses the armed start.
 */
export function loadDepegTokenAllowlist(env) {
  const raw = String(env?.STABLE_DEPEG_TOKEN_ALLOWLIST_JSON ?? "").trim();
  if (!raw) return null;
  const bad = (why) => new LiveSignerError("TOKEN_ALLOWLIST_INVALID", `STABLE_DEPEG_TOKEN_ALLOWLIST_JSON ${why}`);
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw bad("is not valid JSON");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw bad("must be a JSON object keyed by chain id");
  const out = new Map();
  for (const [key, list] of Object.entries(parsed)) {
    const chainId = /^[1-9]\d{0,15}$/.test(key) ? Number(key) : NaN;
    if (!Number.isSafeInteger(chainId)) throw bad("has a key that is not a chain id");
    if (!Array.isArray(list) || list.length > 256) throw bad(`chain ${chainId} must be an array of at most 256 addresses`);
    const set = new Set();
    for (const a of list) {
      const addr = typeof a === "string" ? a.toLowerCase() : "";
      if (!TOKEN_ADDRESS_RE.test(addr) || addr === ZERO_ADDRESS) throw bad(`chain ${chainId} has an entry that is not a token address`);
      if (isForbiddenTokenAddress(chainId, addr)) throw bad(`chain ${chainId} lists forbidden token ${addr}`);
      set.add(addr);
    }
    out.set(chainId, set);
  }
  return out;
}

/**
 * Every token address a route touches on chain, canonical lower case: the profit token, the flash loan token, and the
 * tokenIn / tokenOut of every BUILT step (so erc4626 `vault` / `asset` and PSM `gem` / `inToken` / `outToken` count,
 * exactly as the executor approves and measures them). The zero address ("no token") is skipped.
 */
export function depegRouteTokenAddresses(route, { executor } = {}) {
  const out = new Set();
  const add = (v, what) => {
    const a = typeof v === "string" ? v.toLowerCase() : "";
    if (!TOKEN_ADDRESS_RE.test(a)) throw new LiveSignerError("ROUTE_INVALID", `${what} is not an address`);
    if (a !== ZERO_ADDRESS) out.add(a);
  };
  add(route?.profitToken, "profitToken");
  if (route?.path === "FLASH_STEPS") add(route.flash?.loanToken, "flash.loanToken");
  buildStepsFromTemplate(route?.steps, { executor }).forEach((s, i) => {
    add(s.tokenIn, `step ${i} tokenIn`);
    add(s.tokenOut, `step ${i} tokenOut`);
  });
  return out;
}

/**
 * P1-1, the primary control against an algorithmic stable entering under another name: refuse a route that touches a
 * forbidden token ADDRESS on its chain (FORBIDDEN_TOKEN_ADDRESSES_BY_CHAIN), or, when the operator configured
 * STABLE_DEPEG_TOKEN_ALLOWLIST_JSON, any token that is not on that chain's allowlist. Symbols are never consulted.
 */
export function assertDepegRouteTokens(route, { executor, tokenAllowlist = null } = {}) {
  const chainId = Number(route?.chainId);
  if (!Number.isSafeInteger(chainId) || chainId <= 0) throw new LiveSignerError("ROUTE_INVALID", "route.chainId must be a positive integer");
  const allowed = tokenAllowlist === null || tokenAllowlist === undefined ? null : tokenAllowlist instanceof Map ? tokenAllowlist.get(chainId) ?? new Set() : new Set();
  for (const token of depegRouteTokenAddresses(route, { executor })) {
    if (isForbiddenTokenAddress(chainId, token)) throw new LiveSignerError("FORBIDDEN_TOKEN_ADDRESS", `${token} is a forbidden algorithmic stable on chain ${chainId}`);
    if (allowed !== null && !allowed.has(token)) throw new LiveSignerError("TOKEN_NOT_ALLOWLISTED", `${token} is not on the chain ${chainId} token allowlist`);
  }
}

/**
 * P2-2: the route is atomic AND binds for real: its chain has an armed V3 executor, a FROM_PLAN flash has a positive
 * `flashUsdMicroToRaw` scale, and bindV3Route encodes it (sentinel flash amount 1). A broken route stays on the full
 * solvency gate instead of being reported as accepted and then skipped at bind time.
 */
export function isBindableAtomicDepegRoute(route, { executorByChain, nativeUsdMicro = null, tokenAllowlist = null } = {}) {
  if (!isAtomicDepegRoute(route)) return false;
  try {
    const chainId = Number(route.chainId);
    const executor = executorByChain?.get(chainId);
    if (!executor) return false;
    assertDepegRouteTokens(route, { executor, tokenAllowlist });
    let amount;
    if (route.path === "FLASH_STEPS" && route.flash?.amount === "FROM_PLAN") {
      if (!route.flashUsdMicroToRaw || BigInt(route.flashUsdMicroToRaw) <= 0n) return false;
      amount = 1n;
    }
    bindV3Route(route, { executor, overrides: { amount }, nativeUsdMicro: resolveNativeUsd(nativeUsdMicro, chainId) });
    return true;
  } catch {
    return false;
  }
}

/**
 * V3 plans for this cycle's actionable plans. `acceptedIds`: opportunityIds the redemption / par-arb gate accepted;
 * `nativeUsdMicro`: USD micro per native unit (BigInt or `(chainId) => BigInt | null`) for live profit-to-wei valuation.
 * `tokenAllowlist`: loadDepegTokenAllowlist(env) (null = not configured). Every route is checked by token ADDRESS
 * (assertDepegRouteTokens) before it binds: a forbidden or non-allowlisted token skips the plan.
 */
export function buildDepegLivePlans({ plans: scanPlans = [], acceptedIds = new Set(), routes = new Map(), executorByChain, nativeUsdMicro = null, tokenAllowlist = null }) {
  const plans = [];
  const skipped = [];
  for (const p of scanPlans) {
    if (!p?.opportunityId) continue;
    const id = `stable_depeg:${p.opportunityId}`;
    const route = routes.get(lc(p.opportunityId));
    if (!route) {
      skipped.push({ id, reason: "NO_EXECUTION_ROUTE" });
      continue;
    }
    if (!acceptedIds.has(p.opportunityId)) {
      skipped.push({ id, reason: "REDEMPTION_GATE_NOT_ACCEPTED" });
      continue;
    }
    try {
      if (!DEPEG_LIVE_PATHS.has(String(route.path))) throw new LiveSignerError("ROUTE_INVALID", "depeg routes use BATCH_STEPS or FLASH_STEPS");
      const routeChainId = Number(route.chainId);
      const executor = executorByChain.get(routeChainId);
      if (!executor) throw new LiveSignerError("ROUTE_INVALID", `no V3 executor on chain ${route.chainId}`);
      assertDepegRouteTokens(route, { executor, tokenAllowlist });
      let amount;
      if (route.path === "FLASH_STEPS" && route.flash?.amount === "FROM_PLAN") {
        const usd = typeof p.optimalFlashUsdMicro === "bigint" && p.optimalFlashUsdMicro > 0n ? p.optimalFlashUsdMicro : null;
        const scale = route.flashUsdMicroToRaw ? BigInt(route.flashUsdMicroToRaw) : null;
        if (usd === null || scale === null || scale <= 0n) throw new LiveSignerError("ROUTE_INVALID", "FROM_PLAN needs optimalFlashUsdMicro and route.flashUsdMicroToRaw");
        amount = usd * scale;
      }
      const chainNativeUsd = resolveNativeUsd(nativeUsdMicro, routeChainId);
      const { chainId, binding, expectedProfitWei } = bindV3Route(route, { executor, overrides: { amount }, nativeUsdMicro: chainNativeUsd });
      const scannerUsd = typeof p.grossProfitUsdMicro === "bigint"
        ? p.grossProfitUsdMicro
        : typeof p.netProfitUsdMicro === "bigint" ? p.netProfitUsdMicro : null;
      plans.push({
        id, source: p.routeKind ?? "stable_depeg", chainId, kind: "V3", to: executor, data: binding.data, value: 0n, v3: binding,
        expectedProfitWei: expectedProfitWei ?? (scannerUsd !== null ? usdMicroToWei(scannerUsd, chainNativeUsd) : null),
      });
    } catch (err) {
      skipped.push({ id, reason: `${err?.code || "ROUTE_INVALID"}: ${String(err?.message ?? "").slice(0, 120)}` });
    }
  }
  return { plans, skipped };
}
