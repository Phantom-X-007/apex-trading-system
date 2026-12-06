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

import { VENUE_SIGNATURES, bindV3Route, parseRouteTable, usdMicroToWei } from "../keepers_evm/executor_v3_encoder.mjs";
import { functionSelector, parseUrlList } from "../keepers_evm/evm_live_signer.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
export const UNIV4_FLUID_LIVE_PATHS = Object.freeze(new Set(["UNIV4_UNLOCK", "FLASH_STEPS", "BATCH_STEPS"]));

const ZERO_HOOK = `0x${"0".repeat(40)}`;
const V4_SWAP_SELECTOR = functionSelector(VENUE_SIGNATURES.v4Swap);
const fail = (code, message) => Object.assign(new Error(message), { code });

/** UNIV4_FLUID_HOOK_ALLOWLIST: comma-separated V4 hook contracts the owner has reviewed (lower-cased Set). */
export function parseHookAllowlist(raw) {
  const out = new Set();
  for (const part of String(raw ?? "").split(",")) {
    const addr = part.trim().toLowerCase();
    if (!addr) continue;
    if (!/^0x[0-9a-f]{40}$/.test(addr) || addr === ZERO_HOOK) throw new RangeError("UNIV4_FLUID_HOOK_ALLOWLIST has an invalid hook address");
    out.add(addr);
  }
  return out;
}

/**
 * The route is what the executor runs, so the hook check reads the route itself: every PoolManager.swap step (a
 * `v4Swap` template, or a `raw` step carrying the swap selector) must be hookless or name an allow-listed hook.
 * A hook can take a fee, change the swap delta, block the swap or re-enter, whatever its permission bits say.
 */
export function assertRouteHooksAllowed(route, hookAllowlist = new Set()) {
  for (const step of Array.isArray(route?.steps) ? route.steps : []) {
    let hook = null;
    if (step?.kind === "v4Swap") hook = step.hooks ?? ZERO_HOOK;
    else if (step?.kind === "raw" && lc(step.callData).startsWith(V4_SWAP_SELECTOR)) hook = `0x${String(step.callData).slice(10 + 64 * 4 + 24, 10 + 64 * 5)}`;
    if (hook === null) continue;
    const addr = lc(hook).trim();
    if (addr !== ZERO_HOOK && !hookAllowlist.has(addr)) throw fail("HOOK_NOT_ALLOWLISTED", "route swaps through a V4 hook that is not in UNIV4_FLUID_HOOK_ALLOWLIST");
  }
}

/** L1 data fee (wei) a route declares. Chain 1 has none; every other chain must state it (0 where there is none). */
export function routeL1DataFeeWei(route) {
  const raw = route?.l1DataFeeWei ?? (Number(route?.chainId) === 1 ? "0" : null);
  if (raw === null || !/^\d{1,30}$/.test(String(raw))) throw fail("L1_DATA_FEE_UNKNOWN", "a route off chain 1 must declare l1DataFeeWei (0 where the chain charges none)");
  return BigInt(raw);
}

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
export function buildUniv4FluidLivePlans({
  candidates = [], feedById = new Map(), routes = new Map(), executorByChain, gateById = new Map(), nativeUsdMicro = null, hookAllowlist = new Set(),
}) {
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
      assertRouteHooksAllowed(route, hookAllowlist);
      const l1Fee = routeL1DataFeeWei(route);
      const routeChainId = Number(route.chainId);
      const executor = executorByChain.get(routeChainId);
      if (!executor) throw new Error(`no V3 executor on chain ${route.chainId}`);
      const chainNativeUsd = resolveNativeUsd(nativeUsdMicro, routeChainId);
      const { chainId, binding, expectedProfitWei } = bindV3Route(route, { executor, nativeUsdMicro: chainNativeUsd });
      const scannerUsd = typeof cand.grossProfitUsdMicros === "bigint"
        ? cand.grossProfitUsdMicros
        : typeof cand.rawNetProfitUsdMicros === "bigint" ? cand.rawNetProfitUsdMicros : null;
      // The shared signer prices only execution gas. The L1 data fee comes off the probed profit here, so its
      // net-profit gate and its bid both see profit after that fee.
      const netOfL1 = (wei) => (typeof wei === "bigint" ? wei - l1Fee : wei);
      const v3 = l1Fee > 0n ? { ...binding, profitToWei: (raw) => netOfL1(binding.profitToWei(raw)) } : binding;
      plans.push({
        id, source: cand.venue ?? (route.path === "UNIV4_UNLOCK" ? "univ4" : "fluid"), chainId, kind: "V3", to: executor, data: binding.data, value: 0n, v3, l1Fee,
        expectedProfitWei: netOfL1(expectedProfitWei ?? (scannerUsd !== null ? usdMicroToWei(scannerUsd, chainNativeUsd) : null)),
      });
    } catch (err) {
      skipped.push({ id, reason: `${err?.code || "ROUTE_INVALID"}: ${String(err?.message ?? "").slice(0, 120)}` });
    }
  }
  return { plans, skipped };
}
