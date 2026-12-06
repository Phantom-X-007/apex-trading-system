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
  parseRouteTable,
  usdMicroToWei,
} from "../keepers_evm/executor_v3_encoder.mjs";
import { LiveSignerError, ZERO_ADDRESS, isValidAddress, parseUrlList } from "../keepers_evm/evm_live_signer.mjs";
import crypto from "node:crypto";

const lc = (s) => String(s ?? "").toLowerCase();
const CHECK_LIQUIDATION_SIG = "checkLiquidation(address,address,address)";
export const PRELIQUIDATE_TYPES = ["address", "uint256", "uint256", "bytes"];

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
    gasAsset: () => "ETH",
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

/** V3 executeMorphoPreLiq plans for READY Morpho plans that have an owner-verified unwind route for their market. */
export function buildMorphoPreLiqPlans({ morphoPlans = [], routes, executorByChain, nativeUsdMicro = null, chainId: scanChainId = null }) {
  const plans = [];
  const skipped = [];
  for (const p of morphoPlans) {
    if (!p || p.kind !== "MORPHO_PRELIQ_ALERT" || p.level !== "READY" || p.wouldExecute !== true) continue;
    const id = `morpho_preliq:${p.opportunityId}`;
    const route = routes?.get(lc(p.marketId));
    if (!route) {
      skipped.push({ id, reason: "NO_UNWIND_ROUTE" });
      continue;
    }
    try {
      const routeChainId = Number(route.chainId);
      // The plan's facts (PreLiquidation contract, borrower, seize) were read on the Morpho scan chain, and the scanner
      // read the market's loan token and decimals on-chain: an owner route that names another chain, another loan token
      // or other decimals (a 10^12x profit misvaluation between 6 and 18) is refused, never sent in that form.
      if (!Number.isSafeInteger(scanChainId) || routeChainId !== scanChainId) throw new LiveSignerError("ROUTE_CHAIN_MISMATCH", "route chain differs from the Morpho scan chain");
      if (!isValidAddress(p.loanToken) || lc(route.loanToken) !== lc(p.loanToken)) throw new LiveSignerError("LOAN_TOKEN_MISMATCH", "route loanToken is not the market's on-chain loan token");
      const declared = route.profitTokenDecimals;
      if (declared !== undefined && declared !== null && declared !== "" && Number(declared) !== p.loanDecimals) {
        throw new LiveSignerError("LOAN_DECIMALS_MISMATCH", `route profitTokenDecimals differs from the loan token's on-chain decimals (${String(p.loanDecimals).slice(0, 4)})`);
      }
      const executor = executorByChain.get(routeChainId);
      if (!executor) throw new LiveSignerError("PLAN_INVALID", `no V3 executor on chain ${route.chainId}`);
      const { borrower, seizedAssets } = decodePreLiquidateCalldata(p.calldata);
      if (lc(borrower) !== lc(p.borrower)) throw new LiveSignerError("PLAN_INVALID", "calldata borrower differs from the plan");
      const chainNativeUsd = resolveNativeUsd(nativeUsdMicro, routeChainId);
      const { chainId, binding, expectedProfitWei } = bindV3Route({ ...route, path: "MORPHO_PRELIQ" }, {
        executor,
        overrides: { preLiquidation: p.target, borrower, seizedAssets, repaidShares: 0n },
        nativeUsdMicro: chainNativeUsd,
      });
      const usdWei = typeof p.expectedNetUsdMicro === "bigint" ? usdMicroToWei(p.expectedNetUsdMicro, chainNativeUsd) : null;
      // W67-MAX: an exact flash-sized net (wei) outranks every estimate, so a thin-pool partial repay never outranks a
      // deeper opportunity on its linear full-repay figure.
      const sizedWei = typeof p.expectedNetProfitWei === "bigint" && p.expectedNetProfitWei > 0n ? p.expectedNetProfitWei : null;
      plans.push({
        id, source: "morpho_preliq", chainId, kind: "V3", to: executor, data: binding.data, value: 0n, v3: binding,
        expectedProfitWei: sizedWei ?? expectedProfitWei ?? usdWei,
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

const collateralVaultsOf = (plan) => [...new Set((plan.steps ?? []).filter((s) => s?.op === "Vault.liquidate").map((s) => lc(s.collateral)))];

/**
 * Direct-EOA EVC.batch plans for executable Euler batch plans. `ethCall(chainId, { to, data })` reads the vault's
 * checkLiquidation (fresh maxRepay / maxYield); minYield = maxYield x minYieldBps / 10000.
 */
export async function buildEulerEvcPlans({ eulerPlans = [], routes, evc, chainId, signerAddress, liquidatorSubAccountId, ethCall, nowMs, nativeUsdMicro }) {
  const plans = [];
  const skipped = [];
  // Plans are independent and every collateral's checkLiquidation is a read of the same state: all of them are in flight
  // together (one round trip for the whole cycle, not one per leg per plan). Order of the result is unchanged.
  const built = await Promise.all(eulerPlans.map(async (p) => {
    if (!p || p.kind !== "EULER_EVC_BATCH_PLAN" || p.wouldExecute !== true) return null;
    const id = `euler_evc:${p.opportunityId}`;
    try {
      if (!isValidAddress(evc)) throw new LiveSignerError("PLAN_INVALID", "EULER_EVC is not configured");
      const liquidator = evcSubAccount(signerAddress, liquidatorSubAccountId);
      if (lc(p.liquidatorSubAccount) !== lc(liquidator)) throw new LiveSignerError("LIQUIDATOR_OWNER_NOT_SIGNER", "EULER_LIQUIDATOR_OWNER must be the live signer");
      const route = routes?.get(lc(p.vault));
      if (!route) throw new LiveSignerError("NO_UNWIND_ROUTE", "no HIDDEN_EDGES_EULER_ROUTES_JSON entry for this liability vault");
      if (Number(route.chainId ?? chainId) !== chainId) throw new LiveSignerError("PLAN_INVALID", "route chain differs from the Euler chain");
      const chainNativeUsd = resolveNativeUsd(nativeUsdMicro, chainId);
      const expectedProfitWei = typeof p.expectedNetUsdMicro === "bigint" ? usdMicroToWei(p.expectedNetUsdMicro, chainNativeUsd) : null;
      if (expectedProfitWei === null) throw new LiveSignerError("NO_NATIVE_PRICE", "EOA Euler plans need HIDDEN_EDGES_NATIVE_USD to price the expected profit");
      const collaterals = collateralVaultsOf(p);
      if (!collaterals.length) throw new LiveSignerError("PLAN_INVALID", "no collateral legs");
      // W67 review: the signer only enables / seizes collaterals the route lists, so never build a plan it would refuse
      const listed = new Set((Array.isArray(route.collaterals) ? route.collaterals : []).map(lc));
      if (collaterals.some((c) => !listed.has(c))) throw new LiveSignerError("COLLATERAL_NOT_LISTED", "a collateral leg is not in this route's collaterals");
      const minYieldBps = BigInt(route.minYieldBps ?? 9_950);
      if (minYieldBps <= 0n || minYieldBps > 10_000n) throw new LiveSignerError("ROUTES_INVALID", "minYieldBps must be in (0, 10000]");
      const legs = await Promise.all(collaterals.map(async (c) => {
        const ret = await ethCall(chainId, { to: p.vault, data: encodeFunctionCall(CHECK_LIQUIDATION_SIG, [liquidator, p.violator, c]) });
        const [maxRepay, maxYield] = abiDecode(["uint256", "uint256"], ret);
        if (maxRepay === 0n || maxYield === 0n) throw new LiveSignerError("NOT_LIQUIDATABLE", "checkLiquidation reports nothing to repay");
        return { collateral: c, maxRepay, minYield: (maxYield * minYieldBps) / 10_000n };
      }));
      const ctx = { liquidator, owner: lc(signerAddress), liabilityVault: lc(p.vault), evc: lc(evc), collaterals, nowMs };
      const items = [
        { targetContract: evc, onBehalfOfAccount: ZERO_ADDRESS, value: 0n, data: encodeEvcEnableController({ account: liquidator, vault: p.vault }) },
        ...collaterals.map((c) => ({ targetContract: evc, onBehalfOfAccount: ZERO_ADDRESS, value: 0n, data: encodeEvcEnableCollateral({ account: liquidator, vault: c }) })),
        ...legs.map((l) => ({ targetContract: p.vault, onBehalfOfAccount: liquidator, value: 0n, data: encodeEvkLiquidate({ violator: p.violator, collateral: l.collateral, repayAssets: l.maxRepay, minYieldBalance: l.minYield }) })),
        ...buildEulerUnwindItems(route.items, ctx),
      ];
      return { plan: { id, source: "euler_evc", chainId, kind: "EOA", to: lc(evc), data: encodeEvcBatch(items, { evcAddress: evc }), value: 0n, expectedProfitWei } };
    } catch (err) {
      return { skip: { id, reason: `${err?.code || "PLAN_INVALID"}: ${String(err?.message ?? "").slice(0, 120)}` } };
    }
  }));
  for (const b of built) {
    if (b?.plan) plans.push(b.plan);
    else if (b?.skip) skipped.push(b.skip);
  }
  return { plans, skipped };
}

// ---------------------------------------------------------------------------------------------------------------
// L1 data fee (rollups). The shared signer judges a plan against its L2 execution gas only. On a rollup the L1 data
// fee is a second cost charged on top, so it is taken out of the profit the signer judges before a plan reaches it.
// ---------------------------------------------------------------------------------------------------------------
/** Chains that charge no L1 data fee (the fleet's KEEPERS-B-11 list). Every other armed chain must declare a source. */
export const KNOWN_L1_CHAIN_IDS = Object.freeze(new Set([1, 11155111, 17000, 560048, 999]));
/** OP-Stack chains whose GasPriceOracle predeploy is read live by default (OP Mainnet, Base). */
export const OP_STACK_CHAIN_IDS = Object.freeze(new Set([10, 8453]));
export const OP_STACK_GAS_PRICE_ORACLE = "0x420000000000000000000000000000000000000f";
export const L1_DATA_FEE_MARGIN_BPS = 12_500n;
// Stands in for the signed envelope around the calldata (nonce, fees, gas, to, signature): 128 incompressible bytes,
// so the estimate errs high.
const TX_ENVELOPE_FILLER = ["a", "b"].map((s) => crypto.createHash("sha512").update(`apex.hidden_edges.tx_envelope.${s}`).digest("hex")).join("");

/**
 * HIDDEN_EDGES_L1_DATA_FEE_WEI_<chainId> per armed chain: "opstack" (read GasPriceOracle.getL1Fee for the plan's own
 * calldata, x1.25), "included" (the operator states the chain bills no L1 data fee outside the estimated gas: a
 * non-rollup L1, or Arbitrum Nitro), or a positive wei bound per transaction. Unset: nothing on KNOWN_L1_CHAIN_IDS,
 * "opstack" on OP_STACK_CHAIN_IDS, and a refused start on any other chain. On an OP-Stack chain the live read always
 * runs (a wei bound there is a floor and "included" is refused); "0" is refused everywhere: a fee is never zeroed.
 */
export function loadL1DataFeeSources(env, chainIds) {
  const out = new Map();
  for (const cid of chainIds) {
    const name = `HIDDEN_EDGES_L1_DATA_FEE_WEI_${cid}`;
    const raw = String(env?.[name] ?? "").trim();
    const op = OP_STACK_CHAIN_IDS.has(cid);
    if (raw === "") {
      if (!op && !KNOWN_L1_CHAIN_IDS.has(cid)) throw new LiveSignerError("L1_DATA_FEE_UNACCOUNTED", `chain ${cid} is not a known L1: set ${name} to opstack, included or a wei bound`);
      out.set(cid, { mode: op ? "opstack" : "none" });
    } else if (raw === "opstack" || (raw === "included" && !op)) out.set(cid, { mode: raw });
    else if (/^[1-9][0-9]{0,29}$/.test(raw)) out.set(cid, { mode: op ? "opstack" : "static", wei: BigInt(raw) });
    else throw new LiveSignerError("L1_DATA_FEE_CONFIG_INVALID", `${name} must be opstack, ${op ? "" : "included "}or a positive integer of wei`);
  }
  return out;
}

async function readL1DataFeeWei(src, plan, ethCall) {
  if (src.mode === "static") return src.wei;
  const ret = await ethCall(plan.chainId, { to: OP_STACK_GAS_PRICE_ORACLE, data: encodeFunctionCall("getL1Fee(bytes)", [`${plan.data}${TX_ENVELOPE_FILLER}`]) });
  const [fee] = abiDecode(["uint256"], ret);
  if (!(fee > 0n)) throw new LiveSignerError("L1_DATA_FEE_ZERO", "GasPriceOracle.getL1Fee returned 0");
  const padded = (fee * L1_DATA_FEE_MARGIN_BPS + 9_999n) / 10_000n;
  return typeof src.wei === "bigint" && src.wei > padded ? src.wei : padded;
}

/**
 * Take each plan's L1 data fee out of the profit the signer judges: expectedProfitWei and, for a V3 plan, the wei value
 * of the probed on-chain profit (v3.profitToWei), so its net-after-gas gate and its bid both see L2 gas + L1 data fee.
 * A plan on a chain with no declared source, with an unreadable or zero fee, with a fee above the chain's per-transaction
 * cost cap, or whose expected profit the fee consumes is skipped: it never reaches the signer.
 */
export async function applyL1DataFee(plans, { sources, ethCall, maxTxCostWei = () => null }) {
  const skipped = [];
  const out = await Promise.all(plans.map(async (plan) => {
    const skip = (reason) => {
      skipped.push({ id: plan.id, reason });
      return null;
    };
    const src = sources?.get(plan.chainId);
    if (!src) return skip("L2_L1_DATA_FEE_UNACCOUNTED: no L1 data fee source for this chain");
    if (src.mode === "none" || src.mode === "included") return plan;
    let fee;
    try {
      fee = await readL1DataFeeWei(src, plan, ethCall);
    } catch (err) {
      return skip(`L1_DATA_FEE_UNREADABLE: ${String(err?.code || err?.message || "").slice(0, 100)}`);
    }
    const cap = maxTxCostWei(plan.chainId);
    if (typeof cap === "bigint" && fee > cap) return skip(`L1_DATA_FEE_ABOVE_TX_COST_CAP: ${fee} > ${cap}`);
    const net = typeof plan.expectedProfitWei === "bigint" ? plan.expectedProfitWei - fee : null;
    if (net !== null && net <= 0n) return skip(`L1_DATA_FEE_UNPROFITABLE: fee ${fee} >= expected profit ${plan.expectedProfitWei}`);
    const toWei = plan.v3?.profitToWei;
    const v3 = typeof toWei !== "function" ? plan.v3 : {
      ...plan.v3,
      profitToWei: (raw) => {
        const w = toWei(raw);
        return typeof w === "bigint" ? (w > fee ? w - fee : 0n) : null;
      },
    };
    return { ...plan, ...(v3 ? { v3 } : {}), expectedProfitWei: net, l1DataFeeWei: fee };
  }));
  return { plans: out.filter(Boolean), skipped };
}
