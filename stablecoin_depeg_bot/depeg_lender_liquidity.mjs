/**
 * W69 (Lane B) — production flash-loan sizing source of stablecoin_depeg_bot. Read-only: Multicall3 eth_call at the scan
 * block on the bot's chain-verified RPC; no keys, no signing. Ships disarmed with the rest of the bot.
 *
 * Lenders offered are ONLY those ApexAtomicFlashExecutorV3 executes (one flash loan per transaction):
 *   MORPHO (0 bp, Morpho Blue holds the token), BALANCER (0 bp, V2-style vault holds it), AAVE_V3 (flashLoanSimple,
 *   premium FLASHLOAN_PREMIUM_TOTAL read on chain, liquidity = aToken's underlying balance), EULER (EVK vault, 0 bp,
 *   liquidity = cash(), asset() must be the loan token), UNIV4 (PoolManager unlock + take / settle, 0 bp, liquidity =
 *   the PoolManager's token balance). SKY_FLASH (Sky DssFlash) is ERC-3156, which the executor has no path for: refused.
 * A route offers its own flash leg plus owner-declared alternates `flashLenders: { "<LENDER>": { provider, aToken? } }`.
 */
import { FN_BALANCE_OF, SafetyError, USD_MICRO, callMany, defineFn, hasQuorumProviders, quantityToBig, quorumAt, toQuantity } from "./rpc_safety.mjs";
import { SUPPORTED_CHAINS, getPlanSizingModel } from "./psm_depeg_scanner.mjs";
import { OP_GAS_PRICE_ORACLE, isValidAddress, l1FeeModelOf } from "../keepers_evm/evm_live_signer.mjs";
import { usdMicroToWei } from "../keepers_evm/executor_v3_encoder.mjs";
import { depegRouteForPlan } from "./depeg_live_plans.mjs";

const lc = (s) => String(s ?? "").toLowerCase();
/** W69 round 3: a non-zero 20-byte address, lower / upper case or valid EIP-55 (a bad checksum is refused). */
const isAddr = (v) => isValidAddress(v);

/**
 * W69 round 3: a route's `flashUsdMicroToRaw` scale, strictly: a positive bigint, a positive safe integer, or its
 * canonical decimal string. BigInt("") / BigInt(" 1 ") / BigInt("0x10") / BigInt(true) coerce; they are refused (null).
 */
export function parseFlashUsdMicroToRaw(v) {
  if (typeof v === "bigint") return v > 0n ? v : null;
  if (typeof v === "number") return Number.isSafeInteger(v) && v > 0 ? BigInt(v) : null;
  if (typeof v === "string" && /^[1-9]\d{0,36}$/.test(v)) return BigInt(v);
  return null;
}
const FN_EVK_CASH = defineFn("cash()", [], ["uint256"]);
const FN_EVK_ASSET = defineFn("asset()", [], ["address"]);
const FN_AAVE_PREMIUM = defineFn("FLASHLOAN_PREMIUM_TOTAL()", [], ["uint128"]);
const FN_L1_FEE_UPPER = defineFn("getL1FeeUpperBound(uint256)", ["uint256"], ["uint256"]);
/** Unsigned tx size handed to the OP oracle for the sizing (ranking-only) L1 fee estimate; the signer reads its own. */
export const SIZING_L1_TX_BYTES = 1_600n;

/** Lender id -> the route flash kind that executes it (UNIV4 is bound as an executeUniV4Unlock take / settle). */
export const DEPEG_EXECUTABLE_LENDERS = Object.freeze({ MORPHO: "MORPHO", BALANCER: "BALANCER", AAVE_V3: "AAVE", EULER: "EULER", UNIV4: "UNIV4" });
export const SKY_FLASH_REFUSAL = "SKY_FLASH is Sky DssFlash (ERC-3156); ApexAtomicFlashExecutorV3 has no ERC-3156 flash path";
const KIND_BY_ID = Object.freeze({ 0: "MORPHO", 1: "BALANCER", 2: "AAVE_V3", 3: "EULER" });

/** Route flash kind or lender name -> lender id (AAVE / 2 -> AAVE_V3); null when unknown. */
export function lenderIdOf(kind) {
  if (typeof kind === "number" || (typeof kind === "string" && /^\d$/.test(kind))) return Object.hasOwn(KIND_BY_ID, String(kind)) ? KIND_BY_ID[kind] : null;
  if (typeof kind !== "string") return null;
  const k = kind.trim().toUpperCase();
  if (k === "AAVE") return "AAVE_V3";
  return Object.hasOwn(DEPEG_EXECUTABLE_LENDERS, k) || k === "SKY_FLASH" ? k : null;
}

/** Every flash form a FLASH_STEPS route can execute: its own flash leg (wins) plus valid `flashLenders` alternates. */
export function depegRouteLenderForms(route) {
  const forms = new Map();
  const refused = [];
  const extra = route?.flashLenders && typeof route.flashLenders === "object" && !Array.isArray(route.flashLenders) ? route.flashLenders : {};
  for (const [key, v] of Object.entries(extra)) {
    const id = lenderIdOf(key);
    if (id === "SKY_FLASH") refused.push({ lenderId: id, reason: SKY_FLASH_REFUSAL });
    else if (!id) refused.push({ lenderId: String(key).slice(0, 24), reason: "LENDER_NOT_EXECUTABLE" });
    else if (!isAddr(v?.provider)) refused.push({ lenderId: id, reason: "LENDER_PROVIDER_INVALID" });
    else forms.set(id, { provider: lc(v.provider), aToken: isAddr(v.aToken) ? lc(v.aToken) : null });
  }
  const own = lenderIdOf(route?.flash?.kind);
  if (own && own !== "SKY_FLASH" && isAddr(route.flash.provider)) {
    const aToken = isAddr(route.flash.aToken) ? lc(route.flash.aToken) : forms.get(own)?.aToken ?? null;
    forms.set(own, { provider: lc(route.flash.provider), aToken });
  }
  return { forms, refused };
}

/**
 * Re-bind a FLASH_STEPS route's flash leg to the sized lender: unchanged when it already uses it, re-bound to the
 * route's declared form otherwise, `{ reason }` (SIZING_LENDER_NOT_EXECUTABLE / SIZING_LENDER_MISMATCH) when the route has
 * no executable form for that lender. Loan token, amount and steps never change.
 */
export function rebindDepegRouteFlash(route, lenderId) {
  const id = lenderIdOf(lenderId);
  if (id === "SKY_FLASH") return { reason: `SIZING_LENDER_NOT_EXECUTABLE: ${SKY_FLASH_REFUSAL}` };
  if (!id) return { reason: `SIZING_LENDER_NOT_EXECUTABLE: ${String(lenderId).slice(0, 24)}` };
  if (lenderIdOf(route?.flash?.kind) === id) return { route };
  const form = depegRouteLenderForms(route).forms.get(id);
  if (!form) return { reason: `SIZING_LENDER_MISMATCH: sized ${id}, route ${String(route?.flash?.kind).slice(0, 24)} has no executable ${id} form` };
  return { route: { ...route, flash: { ...route.flash, kind: DEPEG_EXECUTABLE_LENDERS[id], provider: form.provider } }, rebound: true };
}

/** One Multicall3 at `blockTag`: each lender's available liquidity (raw loan-token units) and fee; unreadable -> skipped. */
export async function readDepegLenderLiquidity(rpc, { forms, loanToken, chainId, blockTag = "latest" }) {
  const items = [];
  const at = new Map();
  const push = (key, item) => at.set(key, items.push(item) - 1);
  for (const [id, f] of forms) {
    if (id === "EULER") {
      push(`${id}:cash`, { target: f.provider, fn: FN_EVK_CASH });
      push(`${id}:asset`, { target: f.provider, fn: FN_EVK_ASSET });
    } else if (id === "AAVE_V3") {
      if (f.aToken) push(`${id}:bal`, { target: loanToken, fn: FN_BALANCE_OF, args: [f.aToken] });
      push(`${id}:fee`, { target: f.provider, fn: FN_AAVE_PREMIUM });
    } else {
      push(`${id}:bal`, { target: loanToken, fn: FN_BALANCE_OF, args: [f.provider] });
    }
  }
  const opStack = l1FeeModelOf(chainId) === "OP";
  if (opStack) push("l1fee", { target: OP_GAS_PRICE_ORACLE, fn: FN_L1_FEE_UPPER, args: [SIZING_L1_TX_BYTES] });
  const res = await callMany(rpc, items, { blockTag });
  const row = (key) => (at.has(key) && res[at.get(key)]?.ok ? res[at.get(key)].value[0] : null);
  const lenders = [];
  const skipped = [];
  for (const [id, f] of forms) {
    let capacity = row(id === "EULER" ? `${id}:cash` : `${id}:bal`);
    let feeBps;
    // P2-5: a reverted / undecodable asset() (null) never matches; both sides must be real addresses
    if (id === "EULER") {
      const asset = row(`${id}:asset`);
      if (!isAddr(asset) || !isAddr(loanToken) || lc(asset) !== lc(loanToken)) capacity = null;
    }
    if (id === "AAVE_V3") {
      feeBps = row(`${id}:fee`);
      if (!f.aToken) {
        skipped.push({ lenderId: id, reason: "AAVE_ATOKEN_UNCONFIGURED" });
        continue;
      }
      if (feeBps === null || feeBps > 10_000n) capacity = null;
    }
    if (capacity === null) skipped.push({ lenderId: id, reason: "LENDER_LIQUIDITY_UNREADABLE" });
    else if (capacity === 0n) skipped.push({ lenderId: id, reason: "LENDER_NO_LIQUIDITY" });
    else lenders.push({ id, provider: f.provider, capacity, ...(feeBps !== undefined ? { feeBps } : {}) });
  }
  const l1DataFeeWei = opStack ? row("l1fee") : null;
  return { lenders, skipped, l1DataFeeWei, l1FeeUnavailable: opStack && (l1DataFeeWei === null || l1DataFeeWei <= 0n) };
}

function loanTokenDecimals(scale) {
  let d = 6;
  for (let s = scale; s > 1n; s /= 10n) {
    if (s % 10n !== 0n) return null;
    d++;
  }
  return d <= 36 ? d : null;
}

/**
 * The production sizing source runCycle calls with the cycle's plans: for each plan bound to a FROM_PLAN FLASH_STEPS
 * route it reads every executable lender's liquidity for the route's loan token at the scan block and returns a
 * sizeDepegFlashloan input over the scanner's exact live round trip (Curve exact, CLMM multi-tick when hydrated) and the
 * scanner's own search bounds (the owner's maxFlashUsdMicro is never exceeded). Plans with no route (or a BATCH_STEPS /
 * fixed-amount route) get no entry and keep their gate decision. A plan the source cannot price gets `vetoReason`.
 */
export function createDepegProductionSizing({ routes, rpcByChain, nativeUsdFor, minNetProfitUsdMicro = USD_MICRO, lots = 128n, workLimit = 512 }) {
  const chainOk = new Map();
  const rpcChainOk = (chainName, chainId, rpc) => {
    if (Number.isSafeInteger(rpc.chainId)) return Promise.resolve(rpc.chainId === chainId);
    // only a confirmed match is cached: a failed or mismatched answer refuses this cycle and is asked again next cycle
    if (!chainOk.has(chainName)) {
      const p = Promise.resolve().then(() => rpc.call("eth_chainId", [])).then((h) => Number(quantityToBig(h, "eth_chainId")) === chainId, () => false);
      chainOk.set(chainName, p);
      p.then((ok) => { if (!ok) chainOk.delete(chainName); });
    }
    return chainOk.get(chainName);
  };
  const sizeOne = async (plan) => {
    const route = depegRouteForPlan(routes, plan);
    if (!route || route.path !== "FLASH_STEPS" || route.flash?.amount !== "FROM_PLAN") return null;
    const veto = (vetoReason, extra = {}) => ({ chainId: plan.chainId, vetoReason, ...extra });
    const model = getPlanSizingModel(plan);
    if (!model) return veto("SIZING_MODEL_UNAVAILABLE");
    // P2-5: the loan token must be a real address before any lender read is built around it
    if (!isAddr(route.flash?.loanToken)) return veto("LOAN_TOKEN_INVALID");
    const scale = parseFlashUsdMicroToRaw(route.flashUsdMicroToRaw);
    const tokenDecimals = scale !== null ? loanTokenDecimals(scale) : null;
    if (tokenDecimals === null) return veto("LOAN_TOKEN_DECIMALS_UNKNOWN");
    const rpc = rpcByChain?.get?.(plan.chainName);
    if (!rpc || SUPPORTED_CHAINS[plan.chainName]?.chainId !== plan.chainId || !(await rpcChainOk(plan.chainName, plan.chainId, rpc))) {
      return veto("LENDER_RPC_CHAIN_MISMATCH");
    }
    const nativeUsdMicro = nativeUsdFor(plan.chainId);
    if (typeof nativeUsdMicro !== "bigint" || nativeUsdMicro <= 0n) return veto("NATIVE_USD_UNKNOWN");
    const { forms, refused } = depegRouteLenderForms(route);
    // W69 attack matrix: with >= 2 distinct providers the lender balances are read at the scan block's HASH on every one
    // of them in parallel and compared (LENDER_STATE_DISAGREEMENT / LENDER_QUORUM_UNMET); a plan whose scan block was not
    // pinned by hash is never sized on one provider's word.
    let readRpc = rpc;
    if (hasQuorumProviders(rpc)) {
      if (model.blockNumber === null || typeof model.blockHash !== "string") return veto("LENDER_BLOCK_UNPINNED");
      readRpc = quorumAt(rpc, { number: model.blockNumber, hash: model.blockHash }, { disagreement: "LENDER_STATE_DISAGREEMENT", unmet: "LENDER_QUORUM_UNMET" });
    }
    const read = await readDepegLenderLiquidity(readRpc, {
      forms, loanToken: lc(route.flash.loanToken), chainId: plan.chainId, blockTag: model.blockNumber !== null ? toQuantity(model.blockNumber) : "latest",
    });
    const lenderLiquidity = { offered: read.lenders, skipped: [...refused, ...read.skipped] };
    if (read.l1FeeUnavailable) return veto("L1_FEE_UNAVAILABLE", { lenderLiquidity });
    if (read.lenders.length === 0) return veto("NO_EXECUTABLE_LENDER_LIQUIDITY", { lenderLiquidity });
    // WAD (1e18 per USD) <-> raw loan-token units (flashUsdMicroToRaw raw per USD micro): exact for 6 and 18 decimals
    const toRaw = (wad) => (wad * scale) / 10n ** 12n;
    const toWad = (raw) => (raw * 10n ** 12n) / scale;
    const minBorrow = (model.minSearchWad * scale + 10n ** 12n - 1n) / 10n ** 12n || 1n;
    const maxBorrow = toRaw(model.maxSearchWad);
    if (maxBorrow < minBorrow) return veto("SIZING_RANGE_EMPTY", { lenderLiquidity });
    return {
      chainId: plan.chainId,
      lenders: read.lenders,
      quote: (raw) => {
        const out = model.roundTripWad(toWad(raw));
        return out === null ? null : toRaw(out);
      },
      minBorrow,
      maxBorrow,
      gasUnits: model.gasUnits,
      baseFeePerGasWei: model.baseFeeWei,
      ...(read.l1DataFeeWei !== null ? { l1DataFeeWei: read.l1DataFeeWei } : {}),
      tokenDecimals,
      nativeUsdMicro,
      minNetProfitWei: usdMicroToWei(minNetProfitUsdMicro, nativeUsdMicro) ?? 1n,
      lots,
      workLimit,
      lenderLiquidity,
    };
  };
  return async ({ plans = [] } = {}) => {
    const byOpportunity = {};
    const sized = await Promise.all((Array.isArray(plans) ? plans : []).map(async (p) => {
      try {
        return [p?.opportunityId, await sizeOne(p)];
      } catch (e) {
        // a quorum refusal keeps its own code (the plan is vetoed either way)
        const quorum = e instanceof SafetyError && /^LENDER_(STATE_DISAGREEMENT|QUORUM_UNMET)$/.test(e.code);
        return [p?.opportunityId, { chainId: p?.chainId, vetoReason: quorum ? String(e.message).slice(0, 200) : `LENDER_READ_FAILED: ${String(e?.code || e?.message || e).slice(0, 80)}` }];
      }
    }));
    for (const [id, input] of sized) if (typeof id === "string" && input) byOpportunity[id] = input;
    return { byOpportunity };
  };
}
