/**
 * APEX W69 (Lane B) — Morpho Blue standard-liquidation EXECUTION PLAN on Ethereum (1) and Base (8453), for the SIZED
 * candidates of morpho_blue_liq_scanner.mjs. Ships DISARMED: nothing here reads a key, signs or sends. A SIMULATED_READY
 * plan's signer form (`livePlan`, non-enumerable) reaches the shared signer only through the armed runner
 * (HIDDEN_EDGES_LIVE_ARMED=1, default 0), which re-proves the scan block and re-simulates before signing.
 *
 * Executor (sealed, read-only): contracts/ApexAtomicFlashExecutorV3.sol executeFlashSteps (:207-235) with FLASH_MORPHO
 * (:54, :215-217): Morpho.flashLoan(loanToken, F) (0 fee) -> onMorphoFlashLoan (:246-252) runs _runSteps (:312-344):
 *   step 0  Morpho.liquidate(marketParams, borrower, seizedAssets, repaidShares, "") (0xd8eabcb8, not on the forbidden
 *           list :358-370): MODE_CALL approves F to Morpho (reset to 0 after); Morpho pulls repaidAssets <= F;
 *           tokenOut = collateral, so the seized delta is the live amount. Empty data: no onMorphoLiquidate callback.
 *   step 1  SwapRouter02.exactInputSingle(collateral -> loan), live amountIn patched at byte 132, recipient = executor
 * then Morpho pulls F back (:250, :232); _checkNoLoss + _settle (:346-356, :388-394) revert unless the loan-token gain is
 * >= minProfit (> 0). Profit = swapOut - repaidAssets. F = repaidAssets + 10 bp + 1 (interest accrued by inclusion;
 * the unused part goes back to Morpho). liquidateArgs are exactly the scanner's sizing (one of the two is non-zero).
 *
 * On the scan's own quorum (same pin, >= 2 distinct providers), for at most maxExec ranked candidates:
 *   QUOTE    one parallel round: SwapRouter02.factory() and QuoterV2.factory() == the verified Uniswap V3 factory,
 *            executor.operator(); QuoterV2.quoteExactInputSingle(seized collateral) at 100/500/3000/10000. Best tier
 *            must return >= repaidAssets + 1, else QUOTE_SHORTFALL; no pool: NO_SWAP_ROUTE.
 *   SIMULATE eth_call(minProfit = MAX) from operator() at the pin's hash must revert InsufficientProfit(actual, MAX)
 *            with the SAME actual on >= 2 providers; eth_estimateGas(minProfit = 1) at the pin on >= 2 (max, +20 %).
 *   PRICE    net = profitWei - gasUnits x pinned base fee; bid = profitSharePriorityFee (this bot's sizer rule,
 *            HIDDEN_EDGES_MORPHO_BID_SHARE_BPS / _MAX_PRIORITY_WEI); net - tip must clear HIDDEN_EDGES_MORPHO_MIN_NET_PROFIT_WEI.
 * Uniswap V3 single-hop only: no verified Aerodrome / Slipstream quoter exists in this repo, so none is used.
 */
import { SafetyError, errText, defineFn, toQuantity } from "./rpc_and_safety.mjs";
import { profitSharePriorityFee } from "./flashloan_optimal_sizer.mjs";
import { FLASH_KIND, MODE_CALL, STEP_BUILDERS, bindV3Call, decodeV3Revert, encodeFunctionCall } from "../keepers_evm/executor_v3_encoder.mjs";
import { isValidAddress, revertDataOf } from "../keepers_evm/evm_live_signer.mjs";

export const MORPHO_BLUE_LIQ_SOURCE = "morpho_blue_liq";
export const MORPHO_LIQUIDATE_SIG = "liquidate((address,address,address,address,uint256),address,uint256,uint256,bytes)";
export const UNIV3_FEE_TIERS = Object.freeze([100n, 500n, 3_000n, 10_000n]);
export const GAS_HEADROOM_BPS = 12_000n;
export const FLASH_HEADROOM_BPS = 10n;
const BPS = 10_000n;
const MAXU = (1n << 256n) - 1n;
const ZERO = "0x0000000000000000000000000000000000000000";
const SIM_GAS = "0x1c9c380";
/**
 * Uniswap V3 (Uniswap/sdk-core addresses.ts). Re-checked 2026-12-09 on 2 public providers per chain (probe in the PR):
 * SwapRouter02.factory() and QuoterV2.factory() both return `factory`. Same table as keepers_evm PR #833 (not merged
 * under this branch, so not importable); fold the two into one when both land.
 */
export const UNIV3_VENUES = Object.freeze({
  1: Object.freeze({ factory: "0x1f98431c8ad98523631ae4a59f267346ea31f984", router: "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45", quoter: "0x61ffe014ba17989e743c5f6cb21bf9697530b21e" }),
  8453: Object.freeze({ factory: "0x33128a8fc17869897dce68ed026d694621f6fdfd", router: "0x2626664c2603336e57b271c5c0b26f421741e481", quoter: "0x3d4e44eb1374240ce5f1b871ab261cd16335b76a" }),
});
export const FN = Object.freeze({
  quote: defineFn("quoteExactInputSingle((address,address,uint256,uint24,uint160))", ["address", "address", "uint256", "uint24", "uint160"], ["uint256", "uint160", "uint32", "uint256"]),
  factory: defineFn("factory()", [], ["address"]),
  operator: defineFn("operator()", [], ["address"]),
});
const refuse = (code, msg, extra = {}) => Object.assign(new SafetyError(code, msg), extra);

/** HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_<chainId>, else APEX_EXECUTOR_V3_ADDRESS_<chainId>: the signer's own variables. */
export function morphoBlueExecutorFromEnv(env, chainId) {
  const raw = String(env?.[`HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_${chainId}`] || env?.[`APEX_EXECUTOR_V3_ADDRESS_${chainId}`] || "").trim();
  if (raw && !isValidAddress(raw)) throw new SafetyError("INVALID_INPUT", `HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_${chainId} is not a valid non-zero address`);
  return raw ? raw.toLowerCase() : null;
}

export const flashAmountFor = (repaidAssets) => repaidAssets + (repaidAssets * FLASH_HEADROOM_BPS + BPS - 1n) / BPS + 1n;

/** The bound executeFlashSteps call of one sized candidate (Morpho is both the 0-fee lender and step 0's target). */
export function buildMorphoBlueLiquidationCall({ executor, morpho, router, params: p, borrower, liquidateArgs, flashAmount, feeTier, profitToWei = null }) {
  const same = p.collateralToken === p.loanToken;
  const steps = [STEP_BUILDERS.raw({
    target: morpho, tokenIn: p.loanToken, tokenOut: same ? undefined : p.collateralToken, mode: MODE_CALL, amountIn: flashAmount,
    callData: encodeFunctionCall(MORPHO_LIQUIDATE_SIG, [[p.loanToken, p.collateralToken, p.oracle, p.irm, p.lltv], borrower, liquidateArgs.seizedAssets, liquidateArgs.repaidShares, "0x"]),
  })];
  if (!same) steps.push(STEP_BUILDERS.uniV3ExactInputSingle({ router, tokenIn: p.collateralToken, tokenOut: p.loanToken, fee: feeTier, recipient: executor }));
  const binding = bindV3Call("FLASH_STEPS", { flashKind: FLASH_KIND.MORPHO, provider: morpho, loanToken: p.loanToken, amount: flashAmount, steps, profitToken: p.loanToken, minProfit: 1n, profitToWei });
  return { binding, steps };
}

/** One simulation answer per provider: PROFIT:<n> (the InsufficientProfit probe), REVERT:<name>, SUCCESS; null = none. */
async function simulateOn(p, tx, tag) {
  try {
    await p.call("eth_call", [tx, tag]);
    return "SUCCESS";
  } catch (e) {
    const data = revertDataOf(e);
    if (!data) return /revert/i.test(String(e?.message ?? "")) ? "REVERT:NO_DATA" : null;
    const d = decodeV3Revert(data);
    if (d?.name === "InsufficientProfit" && d.args[1] === MAXU) return `PROFIT:${d.args[0]}`;
    return `REVERT:${d?.name ?? data.slice(0, 10)}`;
  }
}
async function estimateOn(p, tx, blockNumber) {
  try {
    const g = BigInt(await p.call("eth_estimateGas", [tx, toQuantity(blockNumber)]));
    return g > 0n && g <= 30_000_000n ? g : null;
  } catch {
    return null;
  }
}
/** Every pinned provider in parallel; >= 2 identical answers and no other answer, else the refusal. */
export async function simulateOnQuorum(q, { executor, operator, binding }) {
  const probe = { from: operator, to: executor, data: binding.encode(MAXU), gas: SIM_GAS };
  const live = { from: operator, to: executor, data: binding.encode(1n) };
  const [sims, gases] = await Promise.all([
    Promise.all(q.scanProviders.map((p) => simulateOn(p, probe, { blockHash: q.head.hash, requireCanonical: true }))),
    Promise.all(q.scanProviders.map((p) => estimateOn(p, live, q.head.number))),
  ]);
  const answers = sims.filter((s) => s !== null);
  if (answers.length < 2) throw refuse("SIM_QUORUM_UNMET", `${answers.length} provider(s) answered the simulation, 2 required`);
  if (answers.some((s) => s !== answers[0])) throw refuse("SIM_PROVIDER_DISAGREEMENT", `providers simulated ${[...new Set(answers)].join(" / ").slice(0, 120)}`);
  if (answers[0] === "SUCCESS") throw refuse("SIM_UNEXPECTED_SUCCESS", "the minProfit = MAX probe did not revert");
  if (answers[0].startsWith("REVERT:")) throw refuse("SIM_REVERTED", answers[0].slice(7));
  const est = gases.filter((g) => g !== null);
  if (est.length < 2) throw refuse("GAS_ESTIMATE_UNAVAILABLE", `${est.length} provider(s) estimated gas, 2 required`);
  return { actual: BigInt(answers[0].slice(7)), gasEstimate: est.reduce((a, b) => (b > a ? b : a)) };
}

async function planOne({ q, chainId, morpho, venue, executor, operator, sizing, toWei, c, quoteRows }) {
  const z = c.plan;
  const same = c.collateralToken === c.loanToken;
  let best = null;
  for (const [i, r] of quoteRows.entries()) if (r.ok && r.value[0] > 0n && (!best || r.value[0] > best.amountOut)) best = { feeTier: UNIV3_FEE_TIERS[i], amountOut: r.value[0] };
  if (!same && !best) throw refuse("NO_SWAP_ROUTE", "no Uniswap V3 pool quotes the seized collateral into the loan token");
  const flashAmount = flashAmountFor(z.repaidAssets);
  const quote = { venue: same ? "NONE_SAME_ASSET" : "UNISWAP_V3", amountIn: z.seizedAssets, amountOut: same ? z.seizedAssets : best.amountOut, feeTier: best?.feeTier ?? null, required: z.repaidAssets + 1n };
  const plan = { flash: { kind: "FLASH_MORPHO", provider: morpho, loanToken: c.loanToken, amount: flashAmount, feeBps: 0 }, liquidateArgs: z.liquidateArgs, quote };
  if (quote.amountOut < quote.required) throw refuse("QUOTE_SHORTFALL", `quote ${quote.amountOut} < repaidAssets + minProfit ${quote.required}`, { plan });
  if (!executor) throw refuse("EXECUTOR_NOT_CONFIGURED", `HIDDEN_EDGES_EXECUTOR_V3_ADDRESS_${chainId} is not set`, { plan });
  if (!operator) throw refuse("EXECUTOR_OPERATOR_UNSET", "executor.operator() is zero or unreadable", { plan });
  const { binding, steps } = buildMorphoBlueLiquidationCall({
    executor, morpho, router: venue.router, params: { loanToken: c.loanToken, collateralToken: c.collateralToken, oracle: c.oracle, irm: c.irm, lltv: c.lltvWad },
    borrower: c.borrower, liquidateArgs: z.liquidateArgs, flashAmount, feeTier: best?.feeTier, profitToWei: (raw) => (typeof raw === "bigint" && raw >= 0n ? toWei(raw) : null),
  });
  Object.assign(plan, { executor, steps: steps.map((s) => ({ target: s.target, tokenIn: s.tokenIn, tokenOut: s.tokenOut, amountIn: s.amountIn, patchOffset: s.patchOffset, selector: s.callData.slice(0, 10) })), calldata: binding.data });
  const sim = await simulateOnQuorum(q, { executor, operator, binding }).catch((e) => { throw Object.assign(e, { plan }); });
  const profitWei = toWei(sim.actual);
  if (typeof profitWei !== "bigint") throw refuse("PROFIT_UNPRICED", "no pinned oracle price converts the loan token to wei", { plan });
  const gasUnits = (sim.gasEstimate * GAS_HEADROOM_BPS) / BPS;
  const baseFeeWei = q.head.baseFeePerGas;
  const gasCostWei = gasUnits * baseFeeWei;
  const netProfitWei = profitWei - gasCostWei;
  const rec = { status: "SIMULATED_READY", plan, simulatedProfit: sim.actual, profitWei, gasEstimate: sim.gasEstimate, gasUnits, baseFeeWei, gasCostWei, netProfitWei };
  if (netProfitWei <= 0n) return { ...rec, status: "GAS_EXCEEDS_PROFIT" };
  const bid = profitSharePriorityFee({ netProfitWei, bidShareBps: sizing.bidShareBps, maxPriorityCapWei: sizing.maxPriorityCapWei, gasUnits });
  const priced = { ...rec, priorityBidWei: bid.tipPaidWei, maxPriorityFeePerGasWei: bid.maxPriorityFeePerGasWei, netAfterBidWei: bid.netAfterTipWei };
  if (bid.netAfterTipWei < sizing.minNetProfitWei) return { ...priced, status: "BELOW_MIN_NET_AFTER_BID" };
  // the signer form: never in keeper_status.json (non-enumerable); only the armed runner reads it
  return Object.defineProperty(priced, "livePlan", {
    enumerable: false,
    value: Object.freeze({
      id: `${MORPHO_BLUE_LIQ_SOURCE}:${chainId}:${c.marketId}:${c.borrower}`, source: MORPHO_BLUE_LIQ_SOURCE, chainId, kind: "V3", to: executor, data: binding.data, value: 0n, v3: binding,
      // before gas (the signer deducts landed gas and any rollup fee itself); the net after gas and bid only ranks
      expectedProfitWei: profitWei, rankProfitWei: bid.netAfterTipWei, priorityFeeHintWei: bid.maxPriorityFeePerGasWei,
      pricedAtBlock: q.head.number, pricedAtBlockHash: q.head.hash, minBlockNumber: q.freshHead?.number > q.head.number ? q.freshHead.number : q.head.number,
    }),
  });
}

/**
 * Plans the first `maxExec` candidates (already ranked) on the scan's quorum; sets candidate.execution on each and
 * returns the timing. Never throws. toWei(rawLoanUnits) is the candidate's pinned-oracle conversion (null: unpriced).
 */
export async function planMorphoBlueExecutions({ q, chainId, morpho, executor = null, candidates, sizing, toWeiFor, maxExec = 8, clock = () => performance.now() }) {
  const t0 = clock();
  const todo = candidates.slice(0, maxExec).filter((c) => c.plan?.status === "SIZED");
  for (const c of candidates) c.execution = todo.includes(c) ? null : { status: c.plan?.status === "SIZED" ? "NOT_RANKED_FOR_EXEC" : "NOT_SIZED" };
  const timing = { quoteMs: 0, simMs: 0, planned: todo.length };
  if (!todo.length) return timing;
  const venue = UNIV3_VENUES[chainId];
  try {
    if (!venue) throw refuse("CHAIN_UNSUPPORTED", `no verified Uniswap V3 venue for chain ${String(chainId).slice(0, 12)}`);
    const shared = [{ target: venue.router, fn: FN.factory }, { target: venue.quoter, fn: FN.factory }, ...(executor ? [{ target: executor, fn: FN.operator }] : [])];
    const quotes = (c) => (c.collateralToken === c.loanToken ? [] : UNIV3_FEE_TIERS.map((f) => ({ target: venue.quoter, fn: FN.quote, args: [c.collateralToken, c.loanToken, c.plan.seizedAssets, f, 0n] })));
    const opts = { mismatchCode: "QUOTE_STATE_MISMATCH" };
    const [s, ...qs] = await Promise.allSettled([q.callMany(shared, opts), ...todo.map((c) => q.callMany(quotes(c), opts))]);
    timing.quoteMs = Math.round(clock() - t0);
    if (s.status === "rejected") throw s.reason;
    if (s.value.slice(0, 2).some((r) => !r.ok || r.value[0] !== venue.factory)) throw refuse("VENUE_WIRING_CHANGED", "SwapRouter02 / QuoterV2 factory() is not the verified Uniswap V3 factory");
    const operator = executor && s.value[2].ok && s.value[2].value[0] !== ZERO ? s.value[2].value[0] : null;
    const t1 = clock();
    await Promise.all(todo.map(async (c, i) => {
      try {
        if (qs[i].status === "rejected") throw qs[i].reason;
        c.execution = await planOne({ q, chainId, morpho, venue, executor, operator, sizing, toWei: toWeiFor(c), c, quoteRows: qs[i].value });
      } catch (e) {
        c.execution = { status: e?.code ?? "EXEC_ERROR", error: errText(e, 160), ...(e?.plan ? { plan: e.plan } : {}) };
      }
    }));
    timing.simMs = Math.round(clock() - t1);
  } catch (e) {
    for (const c of todo) c.execution ??= { status: e?.code ?? "EXEC_ERROR", error: errText(e, 160) };
  }
  return timing;
}

/**
 * The armed runner's forward list from one morpho_blue_liq scan: every SIMULATED_READY signer plan whose executor is
 * the armed chain's configured V3 executor (else refused EXECUTOR_MISMATCH / EXECUTOR_NOT_ARMED).
 */
export function morphoBlueLiqLivePlans(scan, executorByChain) {
  const plans = [];
  const skipped = [];
  for (const c of scan?.candidates ?? []) {
    const p = c?.execution?.livePlan;
    if (!p) continue;
    const armedExec = executorByChain?.get(p.chainId);
    if (!armedExec) skipped.push({ id: p.id, reason: "EXECUTOR_NOT_ARMED: no V3 executor on this armed chain" });
    else if (armedExec.toLowerCase() !== p.to) skipped.push({ id: p.id, reason: "EXECUTOR_MISMATCH: the plan's executor is not the armed chain's" });
    else plans.push(p);
  }
  return { plans, skipped };
}
