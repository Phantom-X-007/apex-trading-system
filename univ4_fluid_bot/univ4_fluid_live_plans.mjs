/**
 * APEX Wave 58 PR-B8 (Lane B) — univ4_fluid_bot live plans: every live path goes through
 * ApexAtomicFlashExecutorV3 (atomic, minProfit > 0, revert-on-loss):
 *   Uniswap V4 flash accounting  -> executeUniV4Unlock(poolManager, abi.encode(Step[]), profitToken, minProfit)
 *   Fluid DEX / Fluid vault legs -> executeFlashSteps(kind, provider, loanToken, amount, Step[], ...) or executeBatchSteps
 * The scanners size and rank opportunities; the exact on-chain route is an owner-verified template carried by the
 * opportunity itself (`execution`) or keyed by opportunityId in UNIV4_FLUID_EXECUTION_ROUTES_JSON. A candidate whose
 * hook-safety gate failed (dynamic hook fee > 50 bp, unsafe hook flags) never reaches the signer. RedStone Atom OEV
 * bids stay with the mev_bot/v3 solver (no live path here).
 */

import { bindV3Route, parseRouteTable, usdMicroToWei } from "../keepers_evm/executor_v3_encoder.mjs";
import { parseUrlList } from "../keepers_evm/evm_live_signer.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
export const UNIV4_FLUID_LIVE_PATHS = Object.freeze(new Set(["UNIV4_UNLOCK", "FLASH_STEPS", "BATCH_STEPS"]));

export function univ4FluidLiveSpec(env = {}) {
  return {
    botId: "univ4_fluid_bot",
    prefix: "UNIV4_FLUID",
    armedKey: "UNIV4_FLUID_LIVE_ARMED",
    defaultChainIds: [1],
    fallbackRpcUrls: () => parseUrlList(env.UNIV4_FLUID_RPC_URLS || env.UNIV4_FLUID_RPC_URL),
    requiresV3: () => true,
    gasAsset: () => "ETH",
  };
}

export function loadUniv4FluidRoutes(env) {
  return parseRouteTable(env.UNIV4_FLUID_EXECUTION_ROUTES_JSON, "UNIV4_FLUID_EXECUTION_ROUTES_JSON");
}

const resolveNativeUsd = (nativeUsdMicro, chainId) => (typeof nativeUsdMicro === "function" ? nativeUsdMicro(chainId) : nativeUsdMicro);

/**
 * V3 plans for this cycle's executable UniV4 / Fluid candidates. `feedById` maps opportunityId -> the input
 * opportunity (for its `execution` block); `gateById` maps opportunityId -> the hook / OEV gate evaluation.
 */
export function buildUniv4FluidLivePlans({ candidates = [], feedById = new Map(), routes = new Map(), executorByChain, gateById = new Map(), nativeUsdMicro = null }) {
  const plans = [];
  const skipped = [];
  for (const cand of candidates) {
    const oppId = cand?.opportunityId;
    if (!oppId) continue; // OEV auctions (auctionId only) are not executed here
    const id = `univ4_fluid:${oppId}`;
    const gate = gateById.get(oppId);
    if (gate && gate.hookSafetyPassed === false) {
      skipped.push({ id, reason: "HOOK_SAFETY_FAILED" });
      continue;
    }
    const route = feedById.get(oppId)?.execution ?? routes.get(lc(oppId));
    if (!route) {
      skipped.push({ id, reason: "NO_EXECUTION_ROUTE" });
      continue;
    }
    try {
      if (!UNIV4_FLUID_LIVE_PATHS.has(String(route.path))) throw new Error(`path ${String(route.path).slice(0, 24)} is not UNIV4_UNLOCK, FLASH_STEPS or BATCH_STEPS`);
      const routeChainId = Number(route.chainId);
      const executor = executorByChain.get(routeChainId);
      if (!executor) throw new Error(`no V3 executor on chain ${route.chainId}`);
      const chainNativeUsd = resolveNativeUsd(nativeUsdMicro, routeChainId);
      const { chainId, binding, expectedProfitWei } = bindV3Route(route, { executor, nativeUsdMicro: chainNativeUsd });
      const scannerUsd = typeof cand.grossProfitUsdMicros === "bigint"
        ? cand.grossProfitUsdMicros
        : typeof cand.rawNetProfitUsdMicros === "bigint" ? cand.rawNetProfitUsdMicros : null;
      plans.push({
        id, source: cand.venue ?? (route.path === "UNIV4_UNLOCK" ? "univ4" : "fluid"), chainId, kind: "V3", to: executor, data: binding.data, value: 0n, v3: binding,
        expectedProfitWei: expectedProfitWei ?? (scannerUsd !== null ? usdMicroToWei(scannerUsd, chainNativeUsd) : null),
      });
    } catch (err) {
      skipped.push({ id, reason: `${err?.code || "ROUTE_INVALID"}: ${String(err?.message ?? "").slice(0, 120)}` });
    }
  }
  return { plans, skipped };
}
