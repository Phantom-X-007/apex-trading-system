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

import { bindV3Route, parseRouteTable, usdMicroToWei } from "../keepers_evm/executor_v3_encoder.mjs";
import { LiveSignerError, parseUrlList } from "../keepers_evm/evm_live_signer.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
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
 * P2-2: the route is atomic AND binds for real: its chain has an armed V3 executor, a FROM_PLAN flash has a positive
 * `flashUsdMicroToRaw` scale, and bindV3Route encodes it (sentinel flash amount 1). A broken route stays on the full
 * solvency gate instead of being reported as accepted and then skipped at bind time.
 */
export function isBindableAtomicDepegRoute(route, { executorByChain, nativeUsdMicro = null } = {}) {
  if (!isAtomicDepegRoute(route)) return false;
  try {
    const chainId = Number(route.chainId);
    const executor = executorByChain?.get(chainId);
    if (!executor) return false;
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
 */
export function buildDepegLivePlans({ plans: scanPlans = [], acceptedIds = new Set(), routes = new Map(), executorByChain, nativeUsdMicro = null }) {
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
