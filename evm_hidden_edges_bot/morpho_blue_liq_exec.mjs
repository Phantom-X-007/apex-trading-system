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
 *   SIMULATE eth_call(minProfit = MAX) from operator() and eth_estimateGas(minProfit = 1), both at the pin's HASH on
 *            every pinned provider, under the agreement rules below (PLAN_AGREEMENT_RULES).
 *   PRICE    net = profitWei - gasUnits x pinned base fee; bid = profitSharePriorityFee (this bot's sizer rule,
 *            HIDDEN_EDGES_MORPHO_BID_SHARE_BPS / _MAX_PRIORITY_WEI); net - tip must clear HIDDEN_EDGES_MORPHO_MIN_NET_PROFIT_WEI.
 *
 * PLAN_AGREEMENT_RULES (#842 r2, Codex REQUEST_CHANGES at 1f4b01e3): the one place they are written down.
 *   PIN       every read behind a plan is at the scan pin's block HASH (EIP-1898 { blockHash, requireCanonical: true })
 *             through the scan quorum's own mechanism (openScanQuorum), never a block number:
 *               - venue wiring, operator() and every quote: q.callMany (the pinned Multicall3 batch; each provider's
 *                 header views must state the pinned number / timestamp / BASEFEE, rows identical, >= 2 providers);
 *               - the simulation (eth_call) and eth_estimateGas cannot run inside Multicall3 (msg.sender must be the
 *                 operator), so each is a raw read tagged with the pin's hash, and a provider's reply counts only once
 *                 q.confirmPin(p) (the same pinned header batch) resolves AFTER that reply landed. A failed confirmPin
 *                 (the provider no longer holds the pin's hash, or states another header for it): NO answer.
 *             Fewer than 2 distinct providers answering: SIM_QUORUM_UNMET / GAS_ESTIMATE_UNAVAILABLE.
 *   ALL       (r3, Codex REQUEST_CHANGES at 9130782d; the repo's quorum rule, PR #828 / openScanQuorum.callMany) EVERY
 *             confirmed answer must agree; never a majority, never a dropped outlier.
 *   ANSWER    (r4, Codex REQUEST_CHANGES at 60e898a5) ONE function decides it: classifyProviderOutcome (rpc_and_safety).
 *             NO_ANSWER is a closed allow-list of transport outcomes only: network failure / timeout, an HTTP status
 *             without a JSON-RPC body (5xx, 429 past the backoff budget), the provider refusing the pin's hash (the
 *             scan quorum's own NOT_CANONICAL_RE wording, no data, no revert), and a failed confirmPin. EVERYTHING else
 *             is an answer: any result, and any JSON-RPC error of any code / message / data (code 3 "execution
 *             failed", -32000 "gas required exceeds allowance", -32015, unknown codes, missing data). An error never
 *             agrees with a result, so one confirmed error refuses the plan, its code recorded. The simulation, the gas
 *             estimate and the quote step (q.callMany: strict, the shared reader's only mode since #847 r3) all use it.
 *   SIM       every confirmed answer's raw bytes (the revert data, or the success return data) are identical across
 *             providers (case-insensitive hex), and none is malformed or an error without revert data, else
 *             SIM_PROVIDER_DISAGREEMENT; only then is the agreed answer decoded.
 *   GAS       every confirmed estimate is a gas quantity (any error / malformed reply: GAS_ESTIMATE_MISMATCH) within
 *             GAS_ESTIMATE_AGREE_BPS (2 %) of the lowest one (max x 10^4 <= min x (10^4 + 200)), else
 *             GAS_ESTIMATE_MISMATCH; the plan uses the MAX. (Clients estimate by binary search with their own tolerance,
 *             geth's is 1.5 %, so two honest clients may differ slightly at the same state; a larger gap means different
 *             state or a bad provider.) All must be in (0, MAX_GAS_ESTIMATE], else GAS_ESTIMATE_OUT_OF_RANGE, so the
 *             headroomed limit stays within the sizer's 30M gas bound.
 *   BASE FEE  the pinned header's own (q.head.baseFeePerGas), which every pinned batch's BASEFEE view attested; never
 *             eth_gasPrice or another block's.
 *   ROUNDING  exact BigInt (planEconomics): every cost rounded UP (gas units = ceil(estimate x 1.2), gas cost = units
 *             x base fee, the tip charged for the whole gas limit), every proceed rounded DOWN (the loan-token -> wei
 *             conversion floors once). The flash fee is 0 (Morpho) and inside the simulated gain anyway (the executor
 *             measures the gain after repaying F). A plan is READY only if net after the bid >= minNetProfitWei, which
 *             must be > 0 (INVALID_INPUT otherwise); net <= 0 is GAS_EXCEEDS_PROFIT, 0 < net after bid < min NET_BELOW_MIN.
 *   STATUS    keeper_status.json never holds calldata: the plan records its keccak256 and byte length only. The
 *             signer form (livePlan, non-enumerable) carries it, read by the armed runner alone.
 * Uniswap V3 single-hop only: no verified Aerodrome / Slipstream quoter exists in this repo, so none is used.
 */
import { SafetyError, classifyProviderOutcome, errText, defineFn, keccak256 } from "./rpc_and_safety.mjs";
import { profitSharePriorityFee } from "./flashloan_optimal_sizer.mjs";
import { FLASH_KIND, MODE_CALL, STEP_BUILDERS, bindV3Call, decodeV3Revert, encodeFunctionCall } from "../keepers_evm/executor_v3_encoder.mjs";
import { isValidAddress } from "../keepers_evm/evm_live_signer.mjs";

export const MORPHO_BLUE_LIQ_SOURCE = "morpho_blue_liq";
export const MORPHO_LIQUIDATE_SIG = "liquidate((address,address,address,address,uint256),address,uint256,uint256,bytes)";
export const UNIV3_FEE_TIERS = Object.freeze([100n, 500n, 3_000n, 10_000n]);
export const GAS_HEADROOM_BPS = 12_000n;
export const FLASH_HEADROOM_BPS = 10n;
/** GAS rule (PLAN_AGREEMENT_RULES): the highest estimate may exceed the lowest by at most this many bp. */
export const GAS_ESTIMATE_AGREE_BPS = 200n;
/** ceil(MAX_GAS_ESTIMATE x 1.2) = 30M, the sizer's gas bound (profitSharePriorityFee). */
export const MAX_GAS_ESTIMATE = 25_000_000n;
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

const ceilDiv = (a, b) => (a + b - 1n) / b; // a >= 0n, b > 0n
const HEX_BYTES = /^0x(?:[0-9a-f]{2})*$/i;
/** The plan's calldata as keeper_status.json may hold it: a hash and a size, never the bytes (STATUS rule). */
export const calldataDigest = (data) => ({ calldataKeccak: keccak256(Buffer.from(String(data).slice(2), "hex")), calldataBytes: (String(data).length - 2) / 2 });

/** One raw read as an outcome for classifyProviderOutcome: { ok: true, result } | { ok: false, error }. Never throws. */
const outcomeOf = (p, method, params) => Promise.resolve().then(() => p.call(method, params)).then((result) => ({ ok: true, result }), (error) => ({ ok: false, error }));
/** An error-as-answer, recorded: its JSON-RPC code and message (bounded, for the refusal text). */
const errLabel = (err) => `code ${String(err.code).slice(0, 24)} ${String(err.message).slice(0, 48)}`.trim();
/**
 * ANSWER (classifyProviderOutcome) -> one simulation answer: SUCCESS (hex result), REVERT (an error carrying hex revert
 * data: the probe's expected InsufficientProfit), ERROR (any other error: never agrees), MALFORMED (a non-hex result).
 */
function simAnswerOf(c) {
  if (c.error === undefined) return typeof c.value === "string" && HEX_BYTES.test(c.value) ? { kind: "SUCCESS", data: c.value.toLowerCase() } : { kind: "MALFORMED", data: "" };
  const data = typeof c.error.data === "string" && HEX_BYTES.test(c.error.data) ? c.error.data.toLowerCase() : null;
  return data !== null ? { kind: "REVERT", data } : { kind: "ERROR", data: errLabel(c.error) };
}
/** ANSWER -> one gas answer: GAS (any hex quantity; the GAS rule judges range), ERROR (any error), MALFORMED. */
function gasAnswerOf(c) {
  if (c.error !== undefined) return { kind: "ERROR", label: errLabel(c.error) };
  return typeof c.value === "string" && /^0x[0-9a-f]+$/i.test(c.value) ? { kind: "GAS", gas: BigInt(c.value) } : { kind: "MALFORMED" };
}
/**
 * PIN rule (r4): one provider's two raw reads at the pin's hash, each classified by classifyProviderOutcome; when
 * either is an ANSWER, q.confirmPin(p) must resolve after both landed, else both are NO_ANSWER (PIN_UNCONFIRMED).
 * Returns { sim, gas }, each null (NO_ANSWER) or the answer.
 */
async function pinnedReadsOn(q, p, probe, live) {
  const tag = { blockHash: q.head.hash, requireCanonical: true };
  const [so, go] = await Promise.all([outcomeOf(p, "eth_call", [probe, tag]), outcomeOf(p, "eth_estimateGas", [live, tag])]);
  let s = classifyProviderOutcome(so);
  let g = classifyProviderOutcome(go);
  if (s.kind === "ANSWER" || g.kind === "ANSWER") {
    const pinConfirmed = await Promise.resolve().then(() => q.confirmPin(p)).then(() => true, () => false);
    s = classifyProviderOutcome({ ...so, pinConfirmed });
    g = classifyProviderOutcome({ ...go, pinConfirmed });
  }
  return { sim: s.kind === "ANSWER" ? simAnswerOf(s) : null, gas: g.kind === "ANSWER" ? gasAnswerOf(g) : null };
}
/** SIM / GAS rules over every pinned provider in parallel (PLAN_AGREEMENT_RULES); throws the named refusal. */
export async function simulateOnQuorum(q, { executor, operator, binding }) {
  if (typeof q?.confirmPin !== "function" || typeof q?.head?.hash !== "string") throw refuse("SIM_QUORUM_UNMET", "no pinned scan quorum (confirmPin / head hash)");
  const probe = { from: operator, to: executor, data: binding.encode(MAXU), gas: SIM_GAS };
  const live = { from: operator, to: executor, data: binding.encode(1n) };
  const got = await Promise.all(q.scanProviders.map((p) => pinnedReadsOn(q, p, probe, live)));
  const answers = got.map((g) => g.sim).filter((s) => s !== null);
  if (answers.length < 2) throw refuse("SIM_QUORUM_UNMET", `${answers.length} provider(s) answered the simulation at the pin's hash, 2 required`);
  const key = (a) => `${a.kind}:${a.data}`;
  // r4: an error without revert data (ERROR) is an answer that never agrees with anything but the same error
  if (answers.some((a) => key(a) !== key(answers[0]) || a.kind === "MALFORMED")) {
    const named = [...new Set(answers.map((a) => (a.kind === "REVERT" ? decodeV3Revert(a.data)?.name ?? a.data.slice(0, 10) : a.kind === "ERROR" ? a.data : a.kind)))];
    throw refuse("SIM_PROVIDER_DISAGREEMENT", `${answers.length} providers returned different or malformed simulation answers (${named.join(" / ").slice(0, 120)})`);
  }
  const a = answers[0];
  if (a.kind === "SUCCESS") throw refuse("SIM_UNEXPECTED_SUCCESS", "the minProfit = MAX probe did not revert");
  if (a.kind === "ERROR") throw refuse("SIM_REVERTED", `every provider answered ${a.data.slice(0, 80)} (no revert data)`);
  const d = a.data === "0x" ? null : decodeV3Revert(a.data);
  if (!(d?.name === "InsufficientProfit" && d.args[1] === MAXU)) throw refuse("SIM_REVERTED", d?.name ?? (a.data === "0x" ? "NO_DATA" : a.data.slice(0, 10)));
  const ests = got.map((g) => g.gas).filter((g) => g !== null);
  if (ests.length < 2) throw refuse("GAS_ESTIMATE_UNAVAILABLE", `${ests.length} provider(s) estimated gas at the pin's hash, 2 required`);
  const odd = ests.filter((g) => g.kind !== "GAS");
  if (odd.length) throw refuse("GAS_ESTIMATE_MISMATCH", `${odd.length} of ${ests.length} confirmed eth_estimateGas answers are not a gas quantity (${[...new Set(odd.map((g) => g.label ?? g.kind))].join(" / ").slice(0, 120)})`);
  const est = ests.map((g) => g.gas);
  const lo = est.reduce((x, y) => (y < x ? y : x));
  const hi = est.reduce((x, y) => (y > x ? y : x));
  if (hi * BPS > lo * (BPS + GAS_ESTIMATE_AGREE_BPS)) throw refuse("GAS_ESTIMATE_MISMATCH", `providers estimated ${lo} .. ${hi} gas at the pin's hash (more than ${GAS_ESTIMATE_AGREE_BPS} bp apart)`);
  if (lo === 0n || hi > MAX_GAS_ESTIMATE) throw refuse("GAS_ESTIMATE_OUT_OF_RANGE", `providers estimated ${lo} .. ${hi} gas, outside (0, ${MAX_GAS_ESTIMATE}]`);
  return { actual: d.args[0], gasEstimate: hi, gasEstimates: est.length };
}

/**
 * ROUNDING rule (PLAN_AGREEMENT_RULES), exact BigInt. profitWei is already rounded down (toWeiOf floors once);
 * gas units round up; the tip is the sizer's per-gas bid charged for the whole limit. Throws INVALID_INPUT unless
 * minNetProfitWei > 0. Returns the numbers and the status (SIMULATED_READY / GAS_EXCEEDS_PROFIT / NET_BELOW_MIN).
 */
export function planEconomics({ profitWei, gasEstimate, baseFeeWei, sizing }) {
  const min = sizing?.minNetProfitWei;
  if (typeof min !== "bigint" || min <= 0n) throw refuse("INVALID_INPUT", "HIDDEN_EDGES_MORPHO_MIN_NET_PROFIT_WEI must be > 0");
  for (const [k, v] of [["profitWei", profitWei], ["gasEstimate", gasEstimate], ["baseFeeWei", baseFeeWei]]) {
    if (typeof v !== "bigint" || v < 0n) throw refuse("INVALID_INPUT", `${k} must be a non-negative bigint`);
  }
  if (gasEstimate === 0n || gasEstimate > MAX_GAS_ESTIMATE) throw refuse("INVALID_INPUT", `gasEstimate must be in (0, ${MAX_GAS_ESTIMATE}]`);
  const gasUnits = ceilDiv(gasEstimate * GAS_HEADROOM_BPS, BPS);
  const gasCostWei = gasUnits * baseFeeWei;
  const netProfitWei = profitWei - gasCostWei;
  const out = { gasUnits, baseFeeWei, gasCostWei, netProfitWei };
  if (netProfitWei <= 0n) return { ...out, status: "GAS_EXCEEDS_PROFIT" };
  const bid = profitSharePriorityFee({ netProfitWei, bidShareBps: sizing.bidShareBps, maxPriorityCapWei: sizing.maxPriorityCapWei, gasUnits });
  const priced = { ...out, priorityBidWei: bid.tipPaidWei, maxPriorityFeePerGasWei: bid.maxPriorityFeePerGasWei, netAfterBidWei: bid.netAfterTipWei };
  return { ...priced, status: bid.netAfterTipWei >= min ? "SIMULATED_READY" : "NET_BELOW_MIN" };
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
  Object.assign(plan, { executor, steps: steps.map((s) => ({ target: s.target, tokenIn: s.tokenIn, tokenOut: s.tokenOut, amountIn: s.amountIn, patchOffset: s.patchOffset, selector: s.callData.slice(0, 10) })), ...calldataDigest(binding.data) });
  const sim = await simulateOnQuorum(q, { executor, operator, binding }).catch((e) => { throw Object.assign(e, { plan }); });
  const profitWei = toWei(sim.actual);
  if (typeof profitWei !== "bigint") throw refuse("PROFIT_UNPRICED", "no pinned oracle price converts the loan token to wei", { plan });
  const econ = planEconomics({ profitWei, gasEstimate: sim.gasEstimate, baseFeeWei: q.head.baseFeePerGas, sizing });
  const rec = { plan, simulatedProfit: sim.actual, profitWei, gasEstimate: sim.gasEstimate, ...econ };
  if (econ.status !== "SIMULATED_READY") return rec;
  // the signer form: never in keeper_status.json (non-enumerable); only the armed runner reads it
  return Object.defineProperty(rec, "livePlan", {
    enumerable: false,
    value: Object.freeze({
      id: `${MORPHO_BLUE_LIQ_SOURCE}:${chainId}:${c.marketId}:${c.borrower}`, source: MORPHO_BLUE_LIQ_SOURCE, chainId, kind: "V3", to: executor, data: binding.data, value: 0n, v3: binding,
      // before gas (the signer deducts landed gas and any rollup fee itself); the net after gas and bid only ranks
      expectedProfitWei: profitWei, rankProfitWei: econ.netAfterBidWei, priorityFeeHintWei: econ.maxPriorityFeePerGasWei,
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
    const opts = { mismatchCode: "QUOTE_STATE_MISMATCH" }; // r4: any provider error refuses (classifyProviderOutcome; the shared reader's only mode, #847 r3)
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
