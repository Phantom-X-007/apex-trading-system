/**
 * APEX Wave 58 PR-B8 (Lane B) — stablecoin_depeg_bot live plans through ApexAtomicFlashExecutorV3:
 *   Sky LitePSM / Curve StableSwap-NG / CLMM par arbitrage -> executeBatchSteps (direct, callback-free PSM / Curve /
 *   Fluid calls) or executeFlashSteps (0 bp Morpho / Balancer / Euler flash, or Aave).
 * The scanner finds and sizes the dislocation; the on-chain route is an owner-verified template keyed by opportunityId
 * in STABLE_DEPEG_EXECUTION_ROUTES_JSON ("amount": "FROM_PLAN" takes the scanner's optimal flash size through a
 * per-route `flashUsdMicroToRaw` scale). Only plans the gate ACCEPTED (never a hard knife-catch on a broken peg) reach
 * the signer: the atomic-route gate for FLASH_STEPS / BATCH_STEPS routes, the redemption / par-arb gate otherwise; the
 * executor enforces minProfit > 0 atomically.
 *
 * Token rule (W69 review round 2): a route binds only when EVERY token it touches is on the operator's allowlist for
 * its chain (STABLE_DEPEG_TOKEN_ALLOWLIST_JSON, required to arm). That question has a complete answer because a live
 * route may only use the step kinds of DEPEG_STEP_TOKEN_OPERANDS, whose every token operand is named and checked, and
 * a missing or zero token operand refuses the route instead of being skipped. The forbidden-address set and the symbol
 * matcher of redemption_par_arb_gate.mjs stay as the second and third layers.
 */

import fs from "node:fs";
import path from "node:path";

import { bindV3Route, buildStepsFromTemplate, parseRouteTable, usdMicroToWei } from "../keepers_evm/executor_v3_encoder.mjs";
import { LiveSignerError, parseUrlList } from "../keepers_evm/evm_live_signer.mjs";
import { isForbiddenTokenAddress } from "./redemption_par_arb_gate.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
const TOKEN_ADDRESS_RE = /^0x[0-9a-f]{40}$/;
const ZERO_ADDRESS = "0x0000000000000000000000000000000000000000";
export const DEPEG_LIVE_PATHS = Object.freeze(new Set(["FLASH_STEPS", "BATCH_STEPS"]));
const CHAIN_RPC_ENV = Object.freeze({ 1: "STABLE_DEPEG_ETH_RPC_URLS", 999: "STABLE_DEPEG_HYPEREVM_RPC_URLS", 43114: "STABLE_DEPEG_AVAX_RPC_URLS", 196: "STABLE_DEPEG_XLAYER_RPC_URLS", 8453: "STABLE_DEPEG_BASE_RPC_URLS", 9745: "STABLE_DEPEG_PLASMA_RPC_URLS", 42161: "STABLE_DEPEG_ARBITRUM_RPC_URLS" });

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

/**
 * W69 routes: the scanner picks one direction per cycle (CURVE_TO_CLMM / CLMM_TO_CURVE, REDEEM_VIA_PSM / MINT_VIA_PSM)
 * and a route encodes exactly one. A key "<opportunityId>:<DIRECTION>" (lower-cased by parseRouteTable) is tried
 * before a plain "<opportunityId>" key, and a route that declares `direction` binds only a plan in that direction, so
 * a plan never executes the reverse leg order. A plain key with no `direction` keeps its old any-direction meaning.
 * Returns { route, reason }: reason NO_EXECUTION_ROUTE / ROUTE_DIRECTION_MISMATCH when route is null.
 */
export function resolveDepegRoute(routes, plan) {
  const id = lc(plan?.opportunityId);
  if (!id || typeof routes?.get !== "function") return { route: null, reason: "NO_EXECUTION_ROUTE" };
  const dir = lc(plan?.direction);
  const route = (dir ? routes.get(`${id}:${dir}`) : undefined) ?? routes.get(id) ?? null;
  if (!route) return { route: null, reason: "NO_EXECUTION_ROUTE" };
  if (route.direction !== undefined && (typeof route.direction !== "string" || lc(route.direction) !== dir)) {
    return { route: null, reason: "ROUTE_DIRECTION_MISMATCH" };
  }
  return { route, reason: null };
}

/** The route for this plan's direction, or null (resolveDepegRoute). */
export const depegRouteForPlan = (routes, plan) => resolveDepegRoute(routes, plan).route;

/**
 * This cycle's routes keyed by plain lower-case opportunityId: each plan's direction-matched route (the shape the
 * reconcile / sizing / bind helpers read). A direction-mismatched route is left out and reported.
 */
export function selectDepegCycleRoutes(plans, routes) {
  const out = new Map();
  const skipped = [];
  for (const p of Array.isArray(plans) ? plans : []) {
    if (!p?.opportunityId) continue;
    const { route, reason } = resolveDepegRoute(routes, p);
    if (route) out.set(lc(p.opportunityId), route);
    else if (reason === "ROUTE_DIRECTION_MISMATCH") skipped.push({ id: `stable_depeg:${p.opportunityId}`, reason: `${reason}: plan ${String(p.direction).slice(0, 24)}` });
  }
  return { routes: out, skipped };
}

/** A route-table predicate over (opportunityId, direction): true when that plan's route passes `ok`. */
export function depegRoutePredicate(routes, ok) {
  const passing = new Set([...(routes ?? new Map()).values()].filter((r) => ok(r)));
  return (opportunityId, direction) => {
    const route = depegRouteForPlan(routes, { opportunityId, direction });
    return route !== null && passing.has(route);
  };
}

/**
 * W69: committed target files. STABLE_DEPEG_TOKEN_ALLOWLIST_FILE / STABLE_DEPEG_EXECUTION_ROUTES_FILE name a JSON file
 * (stablecoin_depeg_bot/targets/token_allowlist.json / depeg_routes.json) that main() inlines into the matching *_JSON
 * variable before anything reads the env, so the dry run, the sizing source and the armed session read the same table.
 * Same strict rules as KEEPER_PEGKEEPER_POOLS_FILE (#776): a file plus a non-blank *_JSON is ambiguous and refused; a
 * missing / unreadable file, a symlink, a non-regular file, a file over 256 KiB, invalid JSON or a table its own loader
 * (loadDepegTokenAllowlist / loadDepegRoutes) refuses is refused (CONFIG_INVALID; main() exits 2 before any I/O).
 * Returns a new env when a file is inlined (the input is never mutated), else the input itself; idempotent.
 */
export const DEPEG_TARGET_FILE_MAX_BYTES = 256 * 1024;
const DEPEG_TARGET_FILES = Object.freeze([
  ["STABLE_DEPEG_TOKEN_ALLOWLIST_FILE", "STABLE_DEPEG_TOKEN_ALLOWLIST_JSON", (env) => loadDepegTokenAllowlist(env)],
  ["STABLE_DEPEG_EXECUTION_ROUTES_FILE", "STABLE_DEPEG_EXECUTION_ROUTES_JSON", (env) => loadDepegRoutes(env)],
]);
export function resolveDepegTargetFiles(env = {}) {
  let out = env;
  for (const [fileVar, jsonVar, load] of DEPEG_TARGET_FILES) {
    const file = String(env?.[fileVar] ?? "").trim();
    if (!file) continue;
    const bad = (why) => new LiveSignerError("CONFIG_INVALID", `${fileVar} ${why}`);
    if (String(env[jsonVar] ?? "").trim()) throw bad(`and a non-blank ${jsonVar} are both set: keep one`);
    const abs = path.resolve(file);
    let text;
    try {
      const st = fs.lstatSync(abs);
      if (st.isSymbolicLink()) throw bad("must not be a symlink");
      if (!st.isFile()) throw bad("must be a regular file");
      if (st.size > DEPEG_TARGET_FILE_MAX_BYTES) throw bad(`is over ${DEPEG_TARGET_FILE_MAX_BYTES} bytes`);
      text = JSON.stringify(JSON.parse(fs.readFileSync(abs, "utf8")));
    } catch (err) {
      if (err instanceof LiveSignerError) throw err;
      throw bad(`is unreadable or not JSON: ${String(err?.code || err?.message || err).slice(0, 80)}`);
    }
    try {
      load({ [jsonVar]: text });
    } catch (err) {
      throw bad(`is refused by its loader: ${String(err?.message ?? err).slice(0, 160)}`);
    }
    if (out === env) out = { ...env };
    out[jsonVar] = text;
    delete out[fileVar];
  }
  return out;
}

const resolveNativeUsd = (nativeUsdMicro, chainId) => (typeof nativeUsdMicro === "function" ? nativeUsdMicro(chainId) : nativeUsdMicro);

/**
 * Operator token allowlist STABLE_DEPEG_TOKEN_ALLOWLIST_JSON = {"<chainId>": ["0x...", ...]}: the redeemable stables
 * (and any wrapped native / vault share a route passes through) this bot may touch on each chain. It is REQUIRED to
 * arm: openDepegLive refuses an armed chain with no entry (BAD_CONFIG) and no route binds without one. Unset -> null.
 * Set -> Map(chainId -> Set(lower-case address)); a chain it does not name allows nothing. Malformed JSON, a bad chain
 * id / address, or a forbidden token on the list refuses the armed start.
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

/** True when `tokenAllowlist` (loadDepegTokenAllowlist) names at least one token on `chainId`. */
export function hasDepegTokenAllowlistFor(tokenAllowlist, chainId) {
  const set = tokenAllowlist instanceof Map ? tokenAllowlist.get(chainId) : null;
  return set instanceof Set && set.size > 0;
}

/**
 * The ONLY step kinds a live depeg route may use, each with EVERY token operand of its template as [in, out] (the
 * executor approves `in` to the step target and measures the balance change of `out`). These are the kinds whose
 * tokens the builder can name completely. Everything else in STEP_BUILDERS is refused (STEP_KIND_NOT_ALLOWED):
 *   - `raw` carries pre-encoded calldata (a UniV3 exactInput path, an aggregator call) whose tokens cannot be read;
 *   - `v4Swap` / `v4Take` / `v4Sync` / `v4Settle` name their tokens as `currency*` inside calldata and only work inside
 *     a PoolManager unlock (path UNIV4_UNLOCK), which is not a depeg path.
 * Adding a kind here means listing all of its token operands.
 */
export const DEPEG_STEP_TOKEN_OPERANDS = Object.freeze({
  uniV3ExactInputSingle: Object.freeze(["tokenIn", "tokenOut"]),
  curveExchange: Object.freeze(["tokenIn", "tokenOut"]),
  psmSellGem: Object.freeze(["gem", "outToken"]),
  psmBuyGem: Object.freeze(["inToken", "gem"]),
  fluidSwapIn: Object.freeze(["tokenIn", "tokenOut"]),
  erc4626Deposit: Object.freeze(["asset", "vault"]),
  erc4626Redeem: Object.freeze(["vault", "asset"]),
});
export const DEPEG_ALLOWED_STEP_KINDS = Object.freeze(Object.keys(DEPEG_STEP_TOKEN_OPERANDS));

/**
 * A route's chain id, strictly: a positive safe integer, or its canonical decimal string ("1", "8453"). `true`, "0x1",
 * " 1 ", 1n, 1.5 and [1] all coerce to a number through Number() and are refused here (ROUTE_INVALID).
 */
export function depegRouteChainId(route) {
  const v = route?.chainId;
  const n = typeof v === "number" ? v : typeof v === "string" && /^[1-9]\d{0,15}$/.test(v) ? Number(v) : NaN;
  if (!Number.isSafeInteger(n) || n <= 0) throw new LiveSignerError("ROUTE_INVALID", "route.chainId must be a positive integer or its decimal string");
  return n;
}

/**
 * Every token address a route touches on chain, canonical lower case: the profit token, the flash loan token, and
 * every token operand of every step TEMPLATE (DEPEG_STEP_TOKEN_OPERANDS). Nothing is skipped: a token operand that is
 * missing, the zero address (what the encoder substitutes for a missing one) or not an address refuses the route
 * (ROUTE_TOKEN_MISSING / ROUTE_INVALID), and a step kind outside the list refuses it (STEP_KIND_NOT_ALLOWED). The
 * built steps are then compared with the template operands, so the encoder cannot approve or measure a token this
 * function did not return.
 */
export function depegRouteTokenAddresses(route, { executor } = {}) {
  const out = new Set();
  const add = (v, what) => {
    if (v === undefined || v === null || v === "") throw new LiveSignerError("ROUTE_TOKEN_MISSING", `${what} is missing`);
    const a = typeof v === "string" ? v.toLowerCase() : "";
    if (!TOKEN_ADDRESS_RE.test(a)) throw new LiveSignerError("ROUTE_INVALID", `${what} is not an address`);
    if (a === ZERO_ADDRESS) throw new LiveSignerError("ROUTE_TOKEN_MISSING", `${what} is the zero address`);
    out.add(a);
    return a;
  };
  const path = String(route?.path ?? "");
  if (!DEPEG_LIVE_PATHS.has(path)) throw new LiveSignerError("ROUTE_INVALID", "depeg routes use BATCH_STEPS or FLASH_STEPS");
  add(route.profitToken, "profitToken");
  if (path === "FLASH_STEPS") add(route.flash?.loanToken, "flash.loanToken");
  const templates = route.steps;
  if (!Array.isArray(templates) || templates.length === 0) throw new LiveSignerError("ROUTE_INVALID", "route template needs steps");
  const declared = templates.map((tpl, i) => {
    const kind = typeof tpl?.kind === "string" ? tpl.kind : "";
    if (!Object.hasOwn(DEPEG_STEP_TOKEN_OPERANDS, kind)) {
      throw new LiveSignerError("STEP_KIND_NOT_ALLOWED", `step ${i}: kind ${JSON.stringify(kind.slice(0, 32))} is not allowed in a live depeg route (allowed: ${DEPEG_ALLOWED_STEP_KINDS.join(", ")})`);
    }
    return DEPEG_STEP_TOKEN_OPERANDS[kind].map((field) => add(Object.hasOwn(tpl, field) ? tpl[field] : undefined, `step ${i} (${kind}) ${field}`));
  });
  buildStepsFromTemplate(templates, { executor }).forEach((s, i) => {
    if (s.tokenIn !== declared[i][0] || s.tokenOut !== declared[i][1]) {
      throw new LiveSignerError("ROUTE_INVALID", `step ${i} (${templates[i].kind}): built tokens differ from the declared token operands`);
    }
  });
  return out;
}

/**
 * The control against an algorithmic stable entering a live route, as a positive rule: EVERY token of the route
 * (depegRouteTokenAddresses: complete, or the route is refused) must be on the operator's allowlist for the route's
 * chain. Order: (1) no token is a forbidden ADDRESS on its chain (FORBIDDEN_TOKEN_ADDRESSES_BY_CHAIN); (2) an allowlist
 * exists (TOKEN_ALLOWLIST_REQUIRED when STABLE_DEPEG_TOKEN_ALLOWLIST_JSON is not configured); (3) every token is on it
 * (a chain it does not name, or a malformed allowlist object, allows nothing). Symbols are never consulted.
 */
export function assertDepegRouteTokens(route, { executor, tokenAllowlist = null } = {}) {
  const chainId = depegRouteChainId(route);
  const tokens = depegRouteTokenAddresses(route, { executor });
  for (const token of tokens) {
    if (isForbiddenTokenAddress(chainId, token)) throw new LiveSignerError("FORBIDDEN_TOKEN_ADDRESS", `${token} is a forbidden algorithmic stable on chain ${chainId}`);
  }
  if (tokenAllowlist === null || tokenAllowlist === undefined) {
    throw new LiveSignerError("TOKEN_ALLOWLIST_REQUIRED", `no token allowlist: set STABLE_DEPEG_TOKEN_ALLOWLIST_JSON for chain ${chainId}`);
  }
  const allowed = tokenAllowlist instanceof Map ? tokenAllowlist.get(chainId) : null;
  for (const token of tokens) {
    if (!(allowed instanceof Set) || !allowed.has(token)) throw new LiveSignerError("TOKEN_NOT_ALLOWLISTED", `${token} is not on the chain ${chainId} token allowlist`);
  }
}

/**
 * W69: a FLASH_STEPS route whose flash kind is UNIV4 borrows through Uniswap V4 PoolManager.unlock (0 bp, any token the
 * PoolManager holds): executeUniV4Unlock with [take(loanToken, executor, amount), ...route steps, sync(loanToken),
 * settle() paying exactly `amount`]. Its tokens are the route's own (the loan token is already allowlist-checked); the
 * flash provider is the PoolManager. Every other route is returned unchanged.
 */
export function depegBindableRoute(route, planAmount) {
  if (route?.path !== "FLASH_STEPS" || String(route.flash?.kind ?? "").trim().toUpperCase() !== "UNIV4") return route;
  const amount = route.flash.amount === "FROM_PLAN" ? planAmount : route.flash.amount;
  const pm = route.flash.provider;
  const cur = route.flash.loanToken;
  const { flash: _flash, ...rest } = route;
  return {
    ...rest,
    path: "UNIV4_UNLOCK",
    poolManager: pm,
    steps: [
      { kind: "v4Take", poolManager: pm, currency: cur, to: "$EXECUTOR", amount },
      ...route.steps,
      { kind: "v4Sync", poolManager: pm, currency: cur },
      { kind: "v4Settle", poolManager: pm, currency: cur, amountIn: amount },
    ],
  };
}

/**
 * P2-2: the route is atomic AND binds for real: its chain has an armed V3 executor, every token it touches is on the
 * allowlist (assertDepegRouteTokens), a FROM_PLAN flash has a positive `flashUsdMicroToRaw` scale, and bindV3Route
 * encodes it (sentinel flash amount 1). A broken route stays on the full solvency gate instead of being reported as
 * accepted and then skipped at bind time.
 */
export function isBindableAtomicDepegRoute(route, { executorByChain, nativeUsdMicro = null, tokenAllowlist = null } = {}) {
  if (!isAtomicDepegRoute(route)) return false;
  try {
    const chainId = depegRouteChainId(route);
    const executor = executorByChain?.get(chainId);
    if (!executor) return false;
    assertDepegRouteTokens(route, { executor, tokenAllowlist });
    let amount;
    if (route.path === "FLASH_STEPS" && route.flash?.amount === "FROM_PLAN") {
      if (!route.flashUsdMicroToRaw || BigInt(route.flashUsdMicroToRaw) <= 0n) return false;
      amount = 1n;
    }
    bindV3Route(depegBindableRoute(route, amount), { executor, overrides: { amount }, nativeUsdMicro: resolveNativeUsd(nativeUsdMicro, chainId) });
    return true;
  } catch {
    return false;
  }
}

/** Stand-in `$EXECUTOR` for reading a dry-run route's token operands (no token operand depends on the executor). */
const DRY_RUN_EXECUTOR = "0x000000000000000000000000000000000000dead";

/**
 * W69 review round 3 (P1-1): the dry-run twin of isBindableAtomicDepegRoute, for a disarmed process that loaded
 * STABLE_DEPEG_EXECUTION_ROUTES_JSON but has no armed executor. A route counts as atomic only when it is a FLASH_STEPS /
 * BATCH_STEPS route on a valid chain whose every token is named (depegRouteTokenAddresses), none is a forbidden
 * address on that chain and, when STABLE_DEPEG_TOKEN_ALLOWLIST_JSON is set, every token is on it (assertDepegRouteTokens).
 * Nothing can sign in dry run; this only decides which gate judges the plan, so the report matches what armed would do.
 */
export function isDryRunAtomicDepegRoute(route, { tokenAllowlist = null } = {}) {
  if (!isAtomicDepegRoute(route)) return false;
  try {
    const chainId = depegRouteChainId(route);
    if (tokenAllowlist !== null && tokenAllowlist !== undefined) {
      assertDepegRouteTokens(route, { executor: DRY_RUN_EXECUTOR, tokenAllowlist });
      return true;
    }
    for (const token of depegRouteTokenAddresses(route, { executor: DRY_RUN_EXECUTOR })) {
      if (isForbiddenTokenAddress(chainId, token)) return false;
    }
    return true;
  } catch {
    return false;
  }
}

/**
 * V3 plans for this cycle's actionable plans. `acceptedIds`: opportunityIds the redemption / par-arb gate accepted;
 * `nativeUsdMicro`: USD micro per native unit (BigInt or `(chainId) => BigInt | null`) for live profit-to-wei valuation.
 * `tokenAllowlist`: loadDepegTokenAllowlist(env), REQUIRED (null binds nothing: TOKEN_ALLOWLIST_REQUIRED). Every route
 * is checked by token ADDRESS (assertDepegRouteTokens) before it binds: a step kind outside DEPEG_ALLOWED_STEP_KINDS,
 * a missing / zero token operand, a forbidden token or a non-allowlisted token skips the plan.
 */
export function buildDepegLivePlans({ plans: scanPlans = [], acceptedIds = new Set(), routes = new Map(), executorByChain, nativeUsdMicro = null, tokenAllowlist = null }) {
  const plans = [];
  const skipped = [];
  for (const p of scanPlans) {
    if (!p?.opportunityId) continue;
    const id = `stable_depeg:${p.opportunityId}`;
    const { route, reason } = resolveDepegRoute(routes, p);
    if (!route) {
      skipped.push({ id, reason });
      continue;
    }
    if (!acceptedIds.has(p.opportunityId)) {
      skipped.push({ id, reason: "REDEMPTION_GATE_NOT_ACCEPTED" });
      continue;
    }
    try {
      if (!DEPEG_LIVE_PATHS.has(String(route.path))) throw new LiveSignerError("ROUTE_INVALID", "depeg routes use BATCH_STEPS or FLASH_STEPS");
      const routeChainId = depegRouteChainId(route);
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
      const { chainId, binding, expectedProfitWei } = bindV3Route(depegBindableRoute(route, amount), { executor, overrides: { amount }, nativeUsdMicro: chainNativeUsd });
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
