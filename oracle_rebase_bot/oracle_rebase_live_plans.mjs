/**
 * APEX Wave 58 PR-B8 (Lane B) — oracle_rebase_bot live plans through ApexAtomicFlashExecutorV3:
 *   LST / ERC-4626 rebase-block arb, Pendle SY <-> PT + YT parity / maturity convergence and oracle-lag pre-staged
 *   trades -> executeFlashSteps (0 bp Morpho / Balancer / Euler, or Aave) or executeBatchSteps.
 * The scanners detect and size the edge (oracle-lag execution stays exactly as the scanners rank it); the on-chain route
 * is an owner-verified template keyed by opportunityId in ORACLE_REBASE_EXECUTION_ROUTES_JSON ("amount": "FROM_PLAN"
 * takes the scanner's optimal flash size through a per-route `flashUsdMicroToRaw` scale). Only gate-ACCEPTED plan
 * objects reach the signer, each on the chain its scan's RPC was verified to be: atomic rebase / Pendle parity / matured-PT plans on an atomic route through the signer-simulation
 * gate, oracle-lag and pull-to-par plans through the Pyth / Chainlink latency + Pendle spread gate; the executor
 * enforces minProfit > 0 atomically and the session signs with minProfit just under the probed profit.
 */

import { bindV3Route, parseRouteTable, usdMicroToWei } from "../keepers_evm/executor_v3_encoder.mjs";
import { LiveSignerError, parseUrlList } from "../keepers_evm/evm_live_signer.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
/** A route's chain as a strict positive integer (a JSON number, or a plain decimal string); anything else is null. */
export function routeChainIdOf(route) {
  const v = typeof route?.chainId === "string" && /^[1-9]\d{0,15}$/.test(route.chainId) ? Number(route.chainId) : route?.chainId;
  return typeof v === "number" && Number.isSafeInteger(v) && v > 0 ? v : null;
}
export const ORACLE_REBASE_LIVE_PATHS = Object.freeze(new Set(["FLASH_STEPS", "BATCH_STEPS"]));

export function oracleRebaseLiveSpec(env = {}) {
  const ids = [env.REBASE_ARB_CHAIN_ID, env.PENDLE_ARB_CHAIN_ID, env.ORACLE_LAG_CHAIN_ID].map((v) => Number(v || 1));
  const rpcFor = (cid) => {
    if (cid === Number(env.REBASE_ARB_CHAIN_ID || 1) && parseUrlList(env.REBASE_ARB_RPC_URLS).length) return parseUrlList(env.REBASE_ARB_RPC_URLS);
    if (cid === Number(env.PENDLE_ARB_CHAIN_ID || 1) && parseUrlList(env.PENDLE_ARB_RPC_URLS).length) return parseUrlList(env.PENDLE_ARB_RPC_URLS);
    if (cid === Number(env.ORACLE_LAG_CHAIN_ID || 1) && parseUrlList(env.ORACLE_LAG_RPC_URLS).length) return parseUrlList(env.ORACLE_LAG_RPC_URLS);
    return parseUrlList(env.ORACLE_REBASE_RPC_URLS);
  };
  return {
    botId: "oracle_rebase_bot",
    prefix: "ORACLE_REBASE",
    armedKey: "ORACLE_REBASE_LIVE_ARMED",
    defaultChainIds: [...new Set(ids)],
    fallbackRpcUrls: rpcFor,
    requiresV3: () => true,
    gasAsset: () => "ETH",
  };
}

/**
 * KEEPERS-B-1: an owner V3 executeFlashSteps / executeBatchSteps route is one atomic transaction; the signer eth_calls
 * and profit-probes that exact calldata and signs an on-chain minProfit (> 0, enforced by bindV3Route).
 */
export function isAtomicOracleRebaseRoute(route) {
  return Boolean(route) && ORACLE_REBASE_LIVE_PATHS.has(String(route.path));
}

export function loadOracleRebaseRoutes(env) {
  return parseRouteTable(env.ORACLE_REBASE_EXECUTION_ROUTES_JSON, "ORACLE_REBASE_EXECUTION_ROUTES_JSON");
}

// P1-3: a matured-PT atomic redeem flash-borrows exactly its optimalNotionalUsdMicro (buildPendlePlan); no other plan
// kind may size a FROM_PLAN flash from a notional.
const maturedRedeemNotional = (p) =>
  p?.kind === "PENDLE_MATURITY_CONVERGENCE_PLAN" && p?.convergenceMode === "MATURED_PT_ATOMIC_REDEEM" ? p.optimalNotionalUsdMicro : null;
const planFlashUsdMicro = (p) =>
  [p.optimalFlashLoanUsdMicro, p.optimalFlashUsdMicro, p.flashLoanUsdMicro, maturedRedeemNotional(p)].find((v) => typeof v === "bigint" && v > 0n) ?? null;
const resolveNativeUsd = (nativeUsdMicro, chainId) => (typeof nativeUsdMicro === "function" ? nativeUsdMicro(chainId) : nativeUsdMicro);

/**
 * P2-2: the route is atomic AND binds for real: its chain has an armed V3 executor, a FROM_PLAN flash has a positive
 * `flashUsdMicroToRaw` scale, and bindV3Route encodes it (sentinel flash amount 1). A broken route stays on the strict
 * latency gate instead of being reported as accepted and then skipped at bind time.
 */
export function isBindableAtomicOracleRebaseRoute(route, { executorByChain, nativeUsdMicro = null } = {}) {
  if (!isAtomicOracleRebaseRoute(route)) return false;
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
 * V3 plans for the evidence gate's accepted entries: [{ scanner, chainId, plan, profitCap }]. Each entry is the plan
 * object the gates decided on, the chain its scan's RPC was VERIFIED to be, and its own profit cap; nothing here is
 * looked up by opportunity id except the owner's route template. Fail closed:
 *   - an entry without a verified chain, or whose id is carried by another entry, is skipped;
 *   - the route must be on the entry's verified chain (never the other way round): ROUTE_CHAIN_MISMATCH;
 *   - the built plan executes on `entry.chainId` with the executor armed for that chain, and carries `profitCap`.
 */
export function buildOracleRebaseLivePlans({ accepted = [], routes = new Map(), executorByChain, nativeUsdMicro = null }) {
  const plans = [];
  const skipped = [];
  const entries = (Array.isArray(accepted) ? accepted : []).filter((e) => e?.plan && typeof e.plan.opportunityId === "string" && e.plan.opportunityId);
  const idCount = new Map();
  for (const e of entries) idCount.set(lc(e.plan.opportunityId), (idCount.get(lc(e.plan.opportunityId)) ?? 0) + 1);
  for (const entry of entries) {
    const p = entry.plan;
    const id = `${entry.scanner}:${p.opportunityId}`;
    if (idCount.get(lc(p.opportunityId)) !== 1) {
      skipped.push({ id, reason: "DUPLICATE_OPPORTUNITY_ID" });
      continue;
    }
    if (!Number.isSafeInteger(entry.chainId) || entry.chainId <= 0) {
      skipped.push({ id, reason: "PLAN_CHAIN_UNVERIFIED" });
      continue;
    }
    if (p.chainId !== undefined && p.chainId !== null && p.chainId !== entry.chainId) {
      skipped.push({ id, reason: "PLAN_CHAIN_MISMATCH" });
      continue;
    }
    const route = routes.get(lc(p.opportunityId));
    if (!route) {
      skipped.push({ id, reason: "NO_EXECUTION_ROUTE" });
      continue;
    }
    try {
      if (!ORACLE_REBASE_LIVE_PATHS.has(String(route.path))) throw new LiveSignerError("ROUTE_INVALID", "oracle_rebase routes use FLASH_STEPS or BATCH_STEPS");
      if (routeChainIdOf(route) !== entry.chainId) {
        throw new LiveSignerError("ROUTE_CHAIN_MISMATCH", `route chain ${String(route.chainId).slice(0, 12)} is not the verified scan chain ${entry.chainId}`);
      }
      const executor = executorByChain.get(entry.chainId);
      if (!executor) throw new LiveSignerError("ROUTE_INVALID", `no V3 executor on chain ${entry.chainId}`);
      let amount;
      if (p.sizing === "live_onchain") {
        // live-depth sized: ONLY the exact raw borrow the scanner quoted, in the very token it read the depth of. Any
        // other route shape (BATCH_STEPS, a fixed flash amount) or a missing / non-bigint / zero size would bind a
        // size or token the scanner never quoted: fail closed.
        if (route.path !== "FLASH_STEPS" || route.flash?.amount !== "FROM_PLAN") throw new LiveSignerError("ROUTE_INVALID", "a live-sized plan binds only a FLASH_STEPS route with flash.amount FROM_PLAN");
        if (typeof p.optimalFlashLoanRaw !== "bigint" || p.optimalFlashLoanRaw <= 0n) throw new LiveSignerError("ROUTE_INVALID", "a live-sized plan needs a positive bigint optimalFlashLoanRaw");
        if (typeof p.flashAssetAddress !== "string" || !p.flashAssetAddress || lc(route.flash.loanToken) !== lc(p.flashAssetAddress)) throw new LiveSignerError("ROUTE_INVALID", "route flash token is not the token the plan was sized in");
        amount = p.optimalFlashLoanRaw;
      } else if (route.path === "FLASH_STEPS" && route.flash?.amount === "FROM_PLAN") {
        const usd = planFlashUsdMicro(p);
        const scale = route.flashUsdMicroToRaw ? BigInt(route.flashUsdMicroToRaw) : null;
        if (usd === null || scale === null || scale <= 0n) throw new LiveSignerError("ROUTE_INVALID", "FROM_PLAN needs the plan's flash size and route.flashUsdMicroToRaw");
        amount = usd * scale;
      }
      const chainNativeUsd = resolveNativeUsd(nativeUsdMicro, entry.chainId);
      const { chainId, binding, expectedProfitWei } = bindV3Route(route, { executor, overrides: { amount }, nativeUsdMicro: chainNativeUsd });
      if (chainId !== entry.chainId) throw new LiveSignerError("ROUTE_CHAIN_MISMATCH", "bound route chain is not the verified scan chain");
      const scannerUsd = typeof p.grossProfitUsdMicro === "bigint"
        ? p.grossProfitUsdMicro
        : typeof p.netProfitUsdMicro === "bigint" ? p.netProfitUsdMicro : null;
      const minBlockNumber = p.minBlockNumber !== undefined && p.minBlockNumber !== null
        ? p.minBlockNumber
        : entry.minBlockNumber !== undefined && entry.minBlockNumber !== null ? entry.minBlockNumber : null;
      plans.push({
        id, source: entry.scanner, chainId: entry.chainId, kind: "V3", to: executor, data: binding.data, value: 0n, v3: binding,
        expectedProfitWei: expectedProfitWei ?? (scannerUsd !== null ? usdMicroToWei(scannerUsd, chainNativeUsd) : null),
        profitCap: entry.profitCap ?? null,
        ...(minBlockNumber !== null ? { minBlockNumber } : {}),
      });
    } catch (err) {
      skipped.push({ id, reason: `${err?.code || "ROUTE_INVALID"}: ${String(err?.message ?? "").slice(0, 120)}` });
    }
  }
  return { plans, skipped };
}
