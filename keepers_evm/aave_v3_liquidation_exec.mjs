/**
 * APEX W69 (Lane B) — Aave v3 liquidation execution plan (PR 3 of 3, on top of aave_v3_liquidation_inputs.mjs). Ships
 * DISARMED: nothing here reads a key, signs or sends (LIVE_BROADCAST_CAPABLE = false). A SIMULATED_READY plan reaches
 * the existing evm_live_signer only through keeper_runner's armed path (KEEPER_LIVE_ARMED=1 + KEEPER_CASCADE_LIVE_PLANS=1).
 *
 * Executor (sealed, read-only): contracts/ApexAtomicFlashExecutorV3.sol executeFlashSteps (:207-235) with FLASH_AAVE
 * (:56, :223-225): flashLoanSimple(debtAsset, borrowAmount) from the Aave Pool itself -> executeOperation (:264-271) runs
 *   step 0  Pool.liquidationCall(collateral, debt, borrower, debtToCover, false): MODE_CALL approves the fixed
 *           debtToCover (an allowance only, no balance check; reset to 0 after), tokenOut = collateral, so the seized
 *           delta is the live amount (:312-342); the Pool pulls the ACTUAL repayment (LiquidationLogic.sol:445-449)
 *   step 1  SwapRouter02.exactInputSingle(collateral -> debt), live amountIn patched at byte 132, recipient = executor
 * then the Pool pulls borrowAmount + premium (:269); _checkNoLoss + _settle (:345-356) revert unless the debt-asset gain is
 * >= minProfit (> 0) and sweep it to the treasury. Aave v3.8 allows this nesting: flashLoanSimple is onlyNotReentrant
 * (checks, never takes, the guard; aave-v3-origin feat/V3.8 @ aedc9dd4 Pool.sol:58-61, :427-433) and liquidationCall is
 * nonReentrant (:363-369); the premium is percentMulCeil (FlashLoanLogic.sol:178). Same-asset pairs need no swap step.
 * Round 3 (#832): the flash loan is the sized ACTUAL repayment (`plan.borrowAmount`, within the Pool's flash capacity),
 * never the request: a request above the capacity that seizes the whole collateral balance repays less than it asks
 * (LiquidationLogic.sol:605-608). If the pulled amount grows before inclusion the transfer fails and the whole call
 * reverts (nothing is lost); the 2-provider simulation at the pin checks the exact amounts.
 *
 * Per chain, on the scan's own quorum (same pin, >= 2 distinct providers), for the SIZED candidates:
 *   QUOTE    ONE parallel round: a shared callMany (SwapRouter02.factory(), QuoterV2.factory() == the verified Uniswap
 *            V3 factory; executor.operator()) and one callMany per candidate (QuoterV2.quoteExactInputSingle of the
 *            seized collateral at fee tiers 100/500/3000/10000 bps-pips); the best tier must return >= flash repayment
 *            (borrowAmount + premium) + minProfit (1 atom), else QUOTE_SHORTFALL
 *   SIMULATE ONE parallel round on every pinned provider: eth_call(minProfit = MAX) from the executor's operator at the
 *            pin's hash must revert InsufficientProfit(actual, MAX) with the SAME actual on >= 2 providers, and
 *            eth_estimateGas(minProfit = 1) at the pin on >= 2 providers (the max is used, +20 %)
 *   PRICE    net = actual (wei at the pinned oracle) - gasUnits x pinned base fee; the bid is computeKeeperPriorityBid
 *            (the keeper cascade's own rule and settings: profit share, min net, per-tx cost cap)
 * Refusal codes (that candidate only, unless shared): CHAIN_UNSUPPORTED, VENUE_WIRING_CHANGED, EXECUTOR_NOT_CONFIGURED,
 * EXECUTOR_OPERATOR_UNSET, NO_SWAP_ROUTE, QUOTE_SHORTFALL, SIM_QUORUM_UNMET, SIM_PROVIDER_DISAGREEMENT, SIM_REVERTED,
 * SIM_UNEXPECTED_SUCCESS, GAS_ESTIMATE_UNAVAILABLE, GAS_EXCEEDS_PROFIT, and the bid rule's own (BELOW_MIN_NET_PROFIT,
 * BASE_GAS_EXCEEDS_TX_COST_CAP, ...). A provider that is down is no answer, never agreement.
 */
import { SafetyError, defineFn, errText, toQuantity } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { FLASH_KIND, MODE_CALL, STEP_BUILDERS, bindV3Call, decodeV3Revert, encodeFunctionCall } from "./executor_v3_encoder.mjs";
import { isValidAddress, revertDataOf } from "./evm_live_signer.mjs";
import { BPS, computeKeeperPriorityBid, debtUnitsToWei, flashFee } from "./flashloan_cascade_planner.mjs";

export const LIVE_BROADCAST_CAPABLE = false;
export const AAVE_V3_LIQUIDATION_SOURCE = "aave_v3_liquidation";
export const UNIV3_FEE_TIERS = Object.freeze([100n, 500n, 3_000n, 10_000n]);
export const GAS_HEADROOM_BPS = 12_000n;
export const LIQUIDATION_CALL_SIG = "liquidationCall(address,address,address,uint256,bool)";
const MAXU = (1n << 256n) - 1n;
const SIM_GAS = "0x1c9c380"; // 30M, as the scan batches
/**
 * Uniswap V3 per chain (Uniswap/sdk-core addresses.ts; on chain 2026-12-09 on 2 public providers per chain:
 * SwapRouter02.factory() and QuoterV2.factory() both return `factory`, and QuoterV2 quotes 1 WETH -> USDC at fee 500).
 */
export const UNIV3_VENUES = Object.freeze({
  1: Object.freeze({ factory: "0x1f98431c8ad98523631ae4a59f267346ea31f984", router: "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45", quoter: "0x61ffe014ba17989e743c5f6cb21bf9697530b21e" }),
  8453: Object.freeze({ factory: "0x33128a8fc17869897dce68ed026d694621f6fdfd", router: "0x2626664c2603336e57b271c5c0b26f421741e481", quoter: "0x3d4e44eb1374240ce5f1b871ab261cd16335b76a" }),
  42161: Object.freeze({ factory: "0x1f98431c8ad98523631ae4a59f267346ea31f984", router: "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45", quoter: "0x61ffe014ba17989e743c5f6cb21bf9697530b21e" }),
});
/** QuoterV2's struct is all-static, so its fields encode exactly like the tuple. */
export const FN = Object.freeze({
  quote: defineFn("quoteExactInputSingle((address,address,uint256,uint24,uint160))", ["address", "address", "uint256", "uint24", "uint160"], ["uint256", "uint160", "uint32", "uint256"]),
  factory: defineFn("factory()", [], ["address"]),
  operator: defineFn("operator()", [], ["address"]),
});

const refuse = (code, msg) => new SafetyError(code, msg);
const asRefusal = (e, extra = {}) => ({ status: e?.code ?? "EXEC_ERROR", error: errText(e, 160), ...extra });

/** KEEPER_EXECUTOR_V3_ADDRESS_<chainId> (else the shared APEX_EXECUTOR_V3_ADDRESS_<chainId>, as the signer reads it). */
export function aaveV3ExecutorsFromEnv(env, chainIds) {
  return new Map(chainIds.map((cid) => {
    const raw = String(env[`KEEPER_EXECUTOR_V3_ADDRESS_${cid}`] || env[`APEX_EXECUTOR_V3_ADDRESS_${cid}`] || "").trim();
    if (raw && !isValidAddress(raw)) throw new RangeError(`KEEPER_EXECUTOR_V3_ADDRESS_${cid} is not a valid non-zero address`);
    return [cid, raw ? raw.toLowerCase() : null];
  }));
}

/**
 * Step[] + bound executeFlashSteps call for one sized plan (profit = the debt asset; the Pool is the flash lender).
 * flashAmount = the sized actual repayment (plan.borrowAmount); debtToCover = the liquidationCall request (>= it).
 */
export function buildAaveV3LiquidationCall({ executor, pool, router, borrower, debtAsset, collateralAsset, debtToCover, flashAmount, feeTier, debtUnitsPerEth, minNetProfitWei }) {
  if (typeof flashAmount !== "bigint" || flashAmount <= 0n || flashAmount > debtToCover) throw refuse("FLASH_AMOUNT_INVALID", "flashAmount must be the actual repayment, 0 < flashAmount <= debtToCover");
  const steps = [STEP_BUILDERS.raw({
    target: pool, tokenIn: debtAsset, tokenOut: collateralAsset === debtAsset ? undefined : collateralAsset, mode: MODE_CALL, amountIn: debtToCover,
    callData: encodeFunctionCall(LIQUIDATION_CALL_SIG, [collateralAsset, debtAsset, borrower, debtToCover, false]),
  })];
  if (collateralAsset !== debtAsset) steps.push(STEP_BUILDERS.uniV3ExactInputSingle({ router, tokenIn: collateralAsset, tokenOut: debtAsset, fee: feeTier, recipient: executor }));
  // the signer spends only profitToWei(minProfit) - gas: the owner's minimum net (all but its own 1 wei) is reserved here
  const profitToWei = (raw) => (typeof raw !== "bigint" || raw < 0n ? null : (w => (w > 0n ? w : 0n))(debtUnitsToWei(raw, debtUnitsPerEth) - (minNetProfitWei - 1n)));
  return bindV3Call("FLASH_STEPS", { flashKind: FLASH_KIND.AAVE, provider: pool, loanToken: debtAsset, amount: flashAmount, steps, profitToken: debtAsset, minProfit: 1n, profitToWei });
}

/** One simulation answer per provider: PROFIT (the InsufficientProfit probe), REVERT (any other), SUCCESS; null = no answer. */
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

/** Simulate one bound call on every pinned provider -> { actual, gasEstimate } or throws its refusal. */
export async function simulate(quorum, { executor, operator, binding }) {
  const { head, scanProviders } = quorum;
  const probe = { from: operator, to: executor, data: binding.encode(MAXU), gas: SIM_GAS };
  const live = { from: operator, to: executor, data: binding.encode(1n) };
  const [sims, gases] = await Promise.all([
    Promise.all(scanProviders.map((p) => simulateOn(p, probe, { blockHash: head.hash, requireCanonical: true }))),
    Promise.all(scanProviders.map((p) => estimateOn(p, live, head.number))),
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

/** Per candidate: QUOTE (already read) -> SIMULATE -> PRICE. Throws its refusal. */
async function planOne({ quorum, chainId, deployment, venue, executor, operator, settings, c, quoteRows }) {
  const z = c.sizing;
  const p = z.plan;
  const fee = flashFee(p.borrowAmount, BigInt(p.flashFeeBps));
  const same = z.collateralAsset === z.debtAsset;
  let best = null;
  if (!same) {
    quoteRows.forEach((r, i) => {
      if (r.ok && (!best || r.value[0] > best.amountOut)) best = { feeTier: UNIV3_FEE_TIERS[i], amountOut: r.value[0] };
    });
    if (!best) throw refuse("NO_SWAP_ROUTE", "no Uniswap V3 pool quotes the seized collateral into the debt asset");
  }
  const amountOut = same ? p.collateralSeized : best.amountOut;
  const quote = { venue: same ? "NONE_SAME_ASSET" : "UNISWAP_V3", amountIn: p.collateralSeized, amountOut, feeTier: best?.feeTier ?? null, flashAmount: p.borrowAmount, debtToCover: p.debtToCover, flashFee: fee, required: p.borrowAmount + fee + 1n };
  // the flash loan is exactly the sized repayment; the swap must return it + premium + minProfit
  if (amountOut < quote.required) throw Object.assign(refuse("QUOTE_SHORTFALL", `quote ${amountOut} < repayment + minProfit ${quote.required}`), { quote });
  if (!executor) throw Object.assign(refuse("EXECUTOR_NOT_CONFIGURED", `KEEPER_EXECUTOR_V3_ADDRESS_${chainId} is not set`), { quote });
  if (!operator) throw Object.assign(refuse("EXECUTOR_OPERATOR_UNSET", "executor.operator() is zero or unreadable"), { quote });
  const binding = buildAaveV3LiquidationCall({
    executor, pool: deployment.pool, router: venue.router, borrower: c.borrower, debtAsset: z.debtAsset, collateralAsset: z.collateralAsset,
    debtToCover: p.debtToCover, flashAmount: p.borrowAmount, feeTier: best?.feeTier, debtUnitsPerEth: z.debtUnitsPerEth, minNetProfitWei: settings.minNetProfitWei,
  });
  let sim;
  try {
    sim = await simulate(quorum, { executor, operator, binding });
  } catch (e) {
    throw Object.assign(e, { quote });
  }
  const gasUnits = (sim.gasEstimate * GAS_HEADROOM_BPS) / BPS;
  const baseFeeWei = quorum.head.baseFeePerGas;
  const profitWei = debtUnitsToWei(sim.actual, z.debtUnitsPerEth);
  const gasCostWei = gasUnits * baseFeeWei;
  const netProfitWei = profitWei - gasCostWei;
  const record = { status: "SIMULATED_READY", executor, quote, simulatedProfit: sim.actual, profitWei, gasEstimate: sim.gasEstimate, gasUnits, gasCostWei, netProfitWei };
  if (netProfitWei <= 0n) return { ...record, status: "GAS_EXCEEDS_PROFIT" };
  const bid = computeKeeperPriorityBid({ netProfitWei, gasUnits, baseFeeWei, bidShareBps: settings.bidShareBps, minNetProfitWei: settings.minNetProfitWei, maxTxCostCapWei: settings.maxTxCostCapWei });
  const priced = { ...record, priorityBidWei: bid.priorityBidWei, maxPriorityFeePerGasWei: bid.maxPriorityFeePerGasWei, netAfterBidWei: bid.netAfterBidWei };
  if (!bid.shouldSend) return { ...priced, status: bid.reason };
  // the signer plan: never in keeper_status.json (non-enumerable), reachable only by the armed runner
  return Object.defineProperty(priced, "livePlan", {
    enumerable: false,
    value: Object.freeze({
      id: `${AAVE_V3_LIQUIDATION_SOURCE}:${chainId}:${c.borrower}:${z.debtAsset}:${z.collateralAsset}`, source: AAVE_V3_LIQUIDATION_SOURCE, chainId, kind: "V3",
      to: executor, data: binding.data, value: 0n, v3: binding, expectedProfitWei: netProfitWei, priorityFeeHintWei: bid.maxPriorityFeePerGasWei,
      pricedAtBlock: quorum.head.number, pricedAtBlockHash: quorum.head.hash, pricedAtBaseFeeWei: baseFeeWei,
    }),
  });
}

/**
 * Per-chain execution planner the borrower scan calls after the sizer, on the same quorum: ({ quorum, chainId,
 * deployment, candidates (with .sizing) }) -> { results (one per candidate), timing: { quoteMs, simMs, execRounds } }.
 * Never throws. settings: keeperCascadeSettings (bidShareBps, minNetProfitWei, maxTxCostCapWei).
 */
export function createAaveV3ExecPlanner({ executors = new Map(), settings, clock = () => performance.now() }) {
  return async ({ quorum, chainId, deployment, candidates }) => {
    const t0 = clock();
    const todo = candidates.map((c) => (c.sizing?.status === "SIZED" && c.sizing.plan ? c : null));
    let results = candidates.map((c, i) => (todo[i] ? null : { status: "NOT_SIZED" }));
    const timing = { quoteMs: 0, simMs: 0, execRounds: 0 };
    if (!todo.some(Boolean)) return { results, timing };
    const venue = UNIV3_VENUES[chainId];
    const executor = executors.get(chainId) ?? null;
    try {
      if (!venue) throw refuse("CHAIN_UNSUPPORTED", `no verified Uniswap V3 venue for chain ${String(chainId).slice(0, 12)}`);
      const shared = [{ target: venue.router, fn: FN.factory }, { target: venue.quoter, fn: FN.factory }, ...(executor ? [{ target: executor, fn: FN.operator }] : [])];
      const perCand = (c) => (c.sizing.collateralAsset === c.sizing.debtAsset ? [] : UNIV3_FEE_TIERS.map((f) => ({
        target: venue.quoter, fn: FN.quote, args: [c.sizing.collateralAsset, c.sizing.debtAsset, c.sizing.plan.collateralSeized, f, 0n],
      })));
      const opts = { mismatchCode: "QUOTE_STATE_MISMATCH" };
      const [s, ...qs] = await Promise.allSettled([quorum.callMany(shared, opts), ...todo.map((c) => (c ? quorum.callMany(perCand(c), opts) : Promise.resolve([])))]);
      timing.quoteMs = clock() - t0;
      timing.execRounds = 1;
      if (s.status === "rejected") throw s.reason;
      if (s.value.slice(0, 2).some((r) => !r.ok || r.value[0] !== venue.factory)) throw refuse("VENUE_WIRING_CHANGED", "SwapRouter02 / QuoterV2 factory() is not the verified Uniswap V3 factory");
      const op = executor && s.value[2].ok && s.value[2].value[0] !== "0x0000000000000000000000000000000000000000" ? s.value[2].value[0] : null;
      const t1 = clock();
      results = await Promise.all(candidates.map(async (c, i) => {
        if (!todo[i]) return results[i];
        try {
          if (qs[i].status === "rejected") throw qs[i].reason;
          return await planOne({ quorum, chainId, deployment, venue, executor, operator: op, settings, c, quoteRows: qs[i].value });
        } catch (e) {
          return asRefusal(e, e?.quote ? { quote: e.quote } : {});
        }
      }));
      if (executor && op) Object.assign(timing, { simMs: clock() - t1, execRounds: 2 });
    } catch (e) {
      results = results.map((r) => r ?? asRefusal(e));
    }
    return { results, timing };
  };
}

/** The armed runner's view: every SIMULATED_READY signer plan in one discovery status (chains in order). */
export function aaveV3LivePlans(status) {
  return (status?.chains ?? []).flatMap((ch) => (ch.candidates ?? []).map((c) => c.execution?.livePlan).filter(Boolean));
}
