/**
 * APEX W69 (Lane B) — Aave v3 liquidation execution plan (PR 3 of 3, on top of aave_v3_liquidation_inputs.mjs). Ships
 * DISARMED: nothing here reads a key, signs or sends (LIVE_BROADCAST_CAPABLE = false). A SIMULATED_READY plan reaches
 * the existing evm_live_signer only through keeper_runner's armed path (KEEPER_LIVE_ARMED=1 + KEEPER_CASCADE_LIVE_PLANS=1).
 *
 * Executor (sealed, read-only): contracts/ApexAtomicFlashExecutorV3.sol executeFlashSteps (:207-235) with FLASH_AAVE
 * (:56, :223-225): flashLoanSimple(debtAsset, borrowAmount) from the Aave Pool itself -> executeOperation (:264-271) runs
 *   step 0  Pool.liquidationCall(collateral, debt, borrower, debtToCover, false): MODE_CALL approves exactly the sized
 *           pull borrowAmount (R5; an allowance only, reset to 0 after), tokenOut = collateral, so the seized delta is
 *           the live amount (:312-342); the Pool pulls the ACTUAL repayment (LiquidationLogic.sol:445-449)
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
 *   SIMULATE ONE parallel round on every pinned provider: eth_call(minProfit = MAX) from the executor's operator and
 *            eth_estimateGas(minProfit = 1), both at the pin's HASH, under EXEC_PLAN_RULES below
 *   PRICE    planEconomics: net = proceeds (wei at the pinned oracle) - gas cost; the bid is computeKeeperPriorityBid
 *            (the keeper cascade's own rule and settings: profit share, min net, per-tx cost cap)
 *
 * EXEC_PLAN_RULES (pre-review hardening of #833 with the rules from the #842 / #845 / #850 reviews; the ONE place they
 * are written down — every function below cites them by number):
 *   R1 PIN      The quote, the simulation eth_call, eth_estimateGas and the base fee all come from the scan's pinned
 *               block HASH through the scan quorum's own mechanism (openScanQuorum: EIP-1898 { blockHash,
 *               requireCanonical: true }, callMany, confirmPin), never a block number, never a second mechanism:
 *                 - wiring, operator() and every quote: quorum.callMany (each provider's pinned Multicall3 batch states
 *                   the pinned number / timestamp / BASEFEE; rows identical on every answering provider);
 *                 - eth_call and eth_estimateGas cannot run inside Multicall3 (msg.sender must be the operator), so each
 *                   is a raw read tagged with the pin's hash, and a provider's replies count only if quorum.confirmPin(p)
 *                   (the same pinned header batch) succeeds AFTER both replies landed; otherwise they are NO_ANSWER;
 *                 - the base fee is the pinned header's (quorum.head.baseFeePerGas), which every pinned batch's BASEFEE
 *                   view attested; never eth_gasPrice, never another block's.
 *   R2 ANSWERS  The single rule for #833 and #842 (round 2, Codex F1 / F2): "A well-formed JSON-RPC 2.0 response for
 *               the request id — result or error object with integer code and string message — is an ANSWER at any
 *               HTTP status, and all answers must agree. NO ANSWER is the closed list: network failure, timeout, a body
 *               that is not a well-formed JSON-RPC response for the request id (whatever the transport in #842
 *               classifies as no-answer), a refused pin hash, a failed pin confirmation. A no-answer provider is simply
 *               absent: at least two distinct providers must still give agreeing answers."
 *               The planner has NO opinion of its own: classifyPinnedReply is a thin mapping of the shared
 *               classifyProviderOutcome (rpc_and_safety.mjs, #842), which reads the transport's typed outcome
 *               (classifyHttpReply -> RpcAnswerError / RpcMalformedReplyError / RpcNoAnswerError) and, through the
 *               failover layer, every endpoint's own outcome (RPC_ALL_ENDPOINTS_FAILED is a no-answer only when EVERY
 *               cause is one; otherwise it is that cause's answer). Where #842 documents a 2xx exception it is followed
 *               exactly: a parseable 2xx body that is not a usable response for our id (another id, `{}`, no result)
 *               is MALFORMED = an ANSWER (fail closed: it refuses), a non-JSON / empty 2xx body is NO_ANSWER (NETWORK),
 *               and the closed-list provider refusals on a non-2xx status (rate limit -32005 / -32011 / 429 wording,
 *               archive, log range) are NO_ANSWER. The quote and wiring batches use the shared quorum's
 *               callMany({ strictAnswers: true }): ONE provider's JSON-RPC error answer on either batch refuses
 *               (QUOTE_STATE_MISMATCH / WIRING_STATE_MISMATCH), never outvoted by two agreeing rows. Every confirmed
 *               answer must agree: never a majority, never a dropped outlier:
 *                 - SIM: byte-identical (revert data, or the success return, case-insensitive; an error without data
 *                   by code + message), none malformed, else SIM_PROVIDER_DISAGREEMENT;
 *                 - GAS: every answer a gas quantity (an error or malformed reply: GAS_ESTIMATE_MISMATCH), the highest
 *                   within GAS_ESTIMATE_AGREE_BPS (2 %) of the lowest (max x 10^4 <= min x 10_200), else
 *                   GAS_ESTIMATE_MISMATCH; agreeing estimates outside (0, MAX_GAS_ESTIMATE] GAS_ESTIMATE_OUT_OF_RANGE;
 *                   the plan is costed at the HIGHEST;
 *                 - at least two confirmed answers from two DISTINCT providers (providerIdentity: the repo's
 *                   rpcProviderKey rule on p.provider, trimmed and lower-cased; a blank identity never counts), else
 *                   SIM_QUORUM_UNMET / GAS_ESTIMATE_UNAVAILABLE.
 *   R3 ROUNDING Exact BigInt (planEconomics): every cost rounded UP (gas units = ceil(estimate x 1.2), gas cost = units x
 *               pinned base fee, the flash premium = percentMulCeil, the bid = the per-gas tip charged on the whole gas
 *               limit), every proceed rounded DOWN (debt units -> wei floors once, at the rounded-UP debtUnitsPerEth).
 *               No L2 data fee is modelled here (the signer prices the rollup fee at its own head). A plan is forwarded
 *               only if net after bid >= settings.minNetProfitWei, which must be > 0 (createAaveV3ExecPlanner throws
 *               INVALID_INPUT otherwise); net <= 0 is GAS_EXCEEDS_PROFIT, the bid rule's refusals keep their names.
 *   R4 STATUS   keeper_status.json never holds calldata, armed or not: a plan records calldataKeccak + calldataBytes
 *               only. The signer form (livePlan, non-enumerable) carries the bytes, read by the armed runner alone.
 *               Round 2 (Codex F3): NOTHING derived from raw provider text reaches the status file. Every record the
 *               planner returns is built by ONE function, execStatusRecord: a status from the closed list
 *               EXEC_STATUS_CODES (anything else is EXEC_ERROR), the whitelisted numeric fields, the calldata digest,
 *               the configured executor address, the quote's numbers, and `detail` holding only closed-form values
 *               (rpcErrorCode: a JSON-RPC error code as an integer; revertSelector: 4 bytes; counts; gas bounds). No
 *               free-text `error` field exists; an error message never leaves the process.
 *   R5 AMOUNTS  The flash loan is what Aave actually pulls (plan.borrowAmount, #832's aaveV38Executed), and step 0
 *               approves exactly that amount; the request (plan.debtToCover) stays the liquidationCall argument. The
 *               simulated pull is MEASURED, in the same parallel round: a third eth_call per provider, the same call with
 *               step 0 approving borrowAmount - 1, must fail at step 0 (StepFailed(0)) on every confirmed answer (R2
 *               rules: >= 2 distinct providers, identical bytes). The main probe reaching InsufficientProfit proves
 *               pull <= borrowAmount, the under-approved one failing proves pull > borrowAmount - 1: anything else is
 *               SIM_PULL_MISMATCH (a Pool that pulls more than sized already reverts the main probe: SIM_REVERTED).
 *   R6 ONCE     Round 2 (Codex F4): a plan id reaches live.execute AT MOST ONCE across cycles and restarts, whatever
 *               became of its transaction: keeper_runner hands Aave plans over only through the durable handoff journal
 *               (aave_v3_handoff_journal.mjs: lookup first, record (fsync) then hand over, AAVE_PLAN_ALREADY_FORWARDED
 *               forever after; corrupt / unreadable fails closed). The plan id (aaveV3PlanId) binds the chain,
 *               borrower, both assets, the pinned block hash and the calldata keccak. The signer's pending journal
 *               (BLOCKED_PENDING) still guards the chain behind it. With KEEPER_LIVE_ARMED or
 *               KEEPER_CASCADE_LIVE_PLANS off the session is never handed an Aave plan; with both on, Aave plans go
 *               in their OWN live.execute call after the existing one (Codex F5: the scan never delays it).
 * Refusal codes (that candidate only, unless shared): CHAIN_UNSUPPORTED, VENUE_WIRING_CHANGED, EXECUTOR_NOT_CONFIGURED,
 * EXECUTOR_OPERATOR_UNSET, NO_SWAP_ROUTE, QUOTE_SHORTFALL, SIM_QUORUM_UNMET, SIM_PROVIDER_DISAGREEMENT, SIM_REVERTED,
 * SIM_UNEXPECTED_SUCCESS, SIM_PULL_MISMATCH, SIM_PULL_UNPROVABLE, GAS_ESTIMATE_UNAVAILABLE, GAS_ESTIMATE_MISMATCH, GAS_ESTIMATE_OUT_OF_RANGE,
 * GAS_EXCEEDS_PROFIT, and the bid rule's own (BELOW_MIN_NET_PROFIT, BASE_GAS_EXCEEDS_TX_COST_CAP, ...).
 */
import { SafetyError, classifyProviderOutcome, defineFn, keccak256, rpcProviderKey } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { FLASH_KIND, MODE_CALL, STEP_BUILDERS, bindV3Call, decodeV3Revert, encodeFunctionCall } from "./executor_v3_encoder.mjs";
import { isValidAddress } from "./evm_live_signer.mjs";
import { BPS, computeKeeperPriorityBid, debtUnitsToWei, flashFee } from "./flashloan_cascade_planner.mjs";
import { aaveV3PlanId } from "./aave_v3_handoff_journal.mjs";

export const LIVE_BROADCAST_CAPABLE = false;
export const AAVE_V3_LIQUIDATION_SOURCE = "aave_v3_liquidation";
export const UNIV3_FEE_TIERS = Object.freeze([100n, 500n, 3_000n, 10_000n]);
export const GAS_HEADROOM_BPS = 12_000n;
/** R2 GAS: the highest confirmed estimate may exceed the lowest by at most this many bp. */
export const GAS_ESTIMATE_AGREE_BPS = 200n;
/** R2 GAS: ceil(MAX_GAS_ESTIMATE x 1.2) = 30M, the bid rule's and the simulation's gas bound. */
export const MAX_GAS_ESTIMATE = 25_000_000n;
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

const refuse = (code, msg, extra = {}) => Object.assign(new SafetyError(code, msg), extra);
/** R4: a thrown refusal as a status record (closed code + structured detail; the message is never copied). */
const asRefusal = (e, extra = {}) => {
  const known = typeof e?.code === "string" && EXEC_STATUS_CODES.has(e.code);
  const rpc = Number.isSafeInteger(e?.code) ? { rpcErrorCode: e.code } : {};
  return { status: known ? e.code : "EXEC_ERROR", detail: { ...rpc, ...(e?.detail ?? {}) }, ...extra };
};
const ceilDiv = (a, b) => (a + b - 1n) / b; // a >= 0n, b > 0n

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
 * R5: flashAmount = the sized actual repayment (plan.borrowAmount), which step 0 approves exactly; debtToCover = the
 * liquidationCall request (>= it).
 */
export function buildAaveV3LiquidationCall({ executor, pool, router, borrower, debtAsset, collateralAsset, debtToCover, flashAmount, feeTier, debtUnitsPerEth, minNetProfitWei, approveAmount = flashAmount }) {
  if (typeof flashAmount !== "bigint" || flashAmount <= 0n || flashAmount > debtToCover) throw refuse("FLASH_AMOUNT_INVALID", "flashAmount must be the actual repayment, 0 < flashAmount <= debtToCover");
  // approveAmount: only the R5 pull probe passes another value (flashAmount - 1); 0 would mean "the live amount" to the executor
  if (typeof approveAmount !== "bigint" || approveAmount <= 0n || approveAmount > flashAmount) throw refuse("FLASH_AMOUNT_INVALID", "approveAmount must be in (0, flashAmount]");
  const steps = [STEP_BUILDERS.raw({
    target: pool, tokenIn: debtAsset, tokenOut: collateralAsset === debtAsset ? undefined : collateralAsset, mode: MODE_CALL, amountIn: approveAmount,
    callData: encodeFunctionCall(LIQUIDATION_CALL_SIG, [collateralAsset, debtAsset, borrower, debtToCover, false]),
  })];
  if (collateralAsset !== debtAsset) steps.push(STEP_BUILDERS.uniV3ExactInputSingle({ router, tokenIn: collateralAsset, tokenOut: debtAsset, fee: feeTier, recipient: executor }));
  // the signer spends only profitToWei(minProfit) - gas: the owner's minimum net (all but its own 1 wei) is reserved here
  const profitToWei = (raw) => (typeof raw !== "bigint" || raw < 0n ? null : (w => (w > 0n ? w : 0n))(debtUnitsToWei(raw, debtUnitsPerEth) - (minNetProfitWei - 1n)));
  return bindV3Call("FLASH_STEPS", { flashKind: FLASH_KIND.AAVE, provider: pool, loanToken: debtAsset, amount: flashAmount, steps, profitToken: debtAsset, minProfit: 1n, profitToWei });
}

/** R4: the plan's calldata as keeper_status.json may hold it — a keccak256 and a byte length, never the bytes. */
export const calldataDigest = (data) => ({ calldataKeccak: keccak256(Buffer.from(String(data).slice(2), "hex")).toLowerCase(), calldataBytes: (String(data).length - 2) / 2 });

/** R4: the closed list of statuses a candidate.execution record may carry (anything else becomes EXEC_ERROR). */
export const EXEC_STATUS_CODES = Object.freeze(new Set([
  "SIMULATED_READY", "NOT_SIZED", "EXEC_ERROR", "INVALID_INPUT", "FLASH_AMOUNT_INVALID",
  "CHAIN_UNSUPPORTED", "VENUE_WIRING_CHANGED", "EXECUTOR_NOT_CONFIGURED", "EXECUTOR_OPERATOR_UNSET", "NO_SWAP_ROUTE",
  "QUOTE_SHORTFALL", "QUOTE_STATE_MISMATCH", "WIRING_STATE_MISMATCH",
  "SIM_QUORUM_UNMET", "SIM_PROVIDER_DISAGREEMENT", "SIM_REVERTED", "SIM_UNEXPECTED_SUCCESS", "SIM_PULL_MISMATCH", "SIM_PULL_UNPROVABLE",
  "GAS_ESTIMATE_UNAVAILABLE", "GAS_ESTIMATE_MISMATCH", "GAS_ESTIMATE_OUT_OF_RANGE", "GAS_EXCEEDS_PROFIT",
  // the cascade bid rule's refusals (computeKeeperPriorityBid)
  "BELOW_MIN_NET_PROFIT", "BASE_GAS_EXCEEDS_TX_COST_CAP", "REVERT_BUDGET_EXHAUSTED", "INVALID_BIGINT",
  // the scan quorum's own refusals (openScanQuorum.callMany on the quote / wiring round)
  "SCAN_QUORUM_UNMET", "SCAN_PIN_STALE", "STALE_HEAD", "FUTURE_HEAD", "RPC_MALFORMED", "RPC_WRONG_CHAIN", "RPC_RATE_LIMITED",
  "RPC_ALL_ENDPOINTS_FAILED", "SCAN_BLOCK_NOT_CANONICAL", "SCAN_HEADER_MISMATCH", "SCAN_HEADER_UNATTESTED", "BASE_FEE_MISMATCH",
  "BASE_FEE_UNATTESTED", "MULTICALL_LENGTH_MISMATCH", "SCAN_STATE_MISMATCH",
]));
const SELECTOR_RE = /^0x[0-9a-f]{8}$/;
const ADDRESS_RE = /^0x[0-9a-f]{40}$/;
const DIGEST_RE = /^0x[0-9a-f]{64}$/;
const isCount = (v) => Number.isSafeInteger(v) && v >= 0;
const EXEC_BIGINTS = ["simulatedProfit", "profitWei", "gasEstimate", "gasUnits", "gasCostWei", "netProfitWei", "priorityBidWei", "maxPriorityFeePerGasWei", "netAfterBidWei"];
const QUOTE_BIGINTS = ["amountIn", "amountOut", "feeTier", "flashAmount", "debtToCover", "flashFee", "required"];
const QUOTE_VENUES = new Set(["UNISWAP_V3", "NONE_SAME_ASSET"]);
/** R4 detail: each key's only admissible shape (a value of any other shape is dropped). */
const DETAIL_SHAPES = Object.freeze({
  rpcErrorCode: Number.isSafeInteger,
  revertSelector: (v) => typeof v === "string" && SELECTOR_RE.test(v),
  answers: isCount, distinctProviders: isCount, distinctAnswers: isCount, nonQuantity: isCount, malformed: isCount,
  gasLow: (v) => typeof v === "bigint", gasHigh: (v) => typeof v === "bigint",
});
/** R4: 4-byte selector of hex revert data (lower-case), or undefined. */
export const revertSelectorOf = (data) => (typeof data === "string" && /^0x[0-9a-fA-F]{8}/.test(data) ? data.slice(0, 10).toLowerCase() : undefined);

/**
 * R4 STATUS — THE builder of every record the planner returns (createAaveV3ExecPlanner maps each result through it).
 * Copies only: a closed-list status, whitelisted bigint / count fields, the calldata digest, the configured executor,
 * the quote's numbers and closed-form `detail`; everything else (strings from errors, provider replies, any field not
 * listed) is dropped. A SIMULATED_READY record keeps its non-enumerable signer form (livePlan), never serialised.
 */
export function execStatusRecord(r) {
  const out = { status: typeof r?.status === "string" && EXEC_STATUS_CODES.has(r.status) ? r.status : "EXEC_ERROR" };
  if (typeof r?.executor === "string" && ADDRESS_RE.test(r.executor)) out.executor = r.executor;
  if (r?.quote && typeof r.quote === "object") {
    const q = { venue: QUOTE_VENUES.has(r.quote.venue) ? r.quote.venue : null };
    for (const k of QUOTE_BIGINTS) if (typeof r.quote[k] === "bigint") q[k] = r.quote[k];
    out.quote = q;
  }
  if (typeof r?.calldataKeccak === "string" && DIGEST_RE.test(r.calldataKeccak)) out.calldataKeccak = r.calldataKeccak;
  if (isCount(r?.calldataBytes)) out.calldataBytes = r.calldataBytes;
  for (const k of EXEC_BIGINTS) if (typeof r?.[k] === "bigint") out[k] = r[k];
  if (isCount(r?.gasEstimates)) out.gasEstimates = r.gasEstimates;
  if (r?.detail && typeof r.detail === "object") {
    const d = {};
    for (const [k, ok] of Object.entries(DETAIL_SHAPES)) if (Object.hasOwn(r.detail, k) && ok(r.detail[k])) d[k] = r.detail[k];
    if (Object.keys(d).length) out.detail = d;
  }
  if (out.status === "SIMULATED_READY" && r?.livePlan && typeof r.livePlan === "object") {
    if (typeof r.livePlan.id === "string" && /^aave_v3_liquidation:[1-9][0-9]{0,15}:0x[0-9a-f]{64}$/.test(r.livePlan.id)) out.planId = r.livePlan.id;
    Object.defineProperty(out, "livePlan", { enumerable: false, value: r.livePlan });
  }
  return out;
}

/**
 * R2 distinctness: the repo's rpcProviderKey rule applied to a provider's `provider` tag (makeFailoverRpc tags each
 * provider client with rpcProviderKey(url) ?? its redacted URL); trimmed and lower-cased first, a bare host is read as
 * https://host. A blank or missing tag is null (it never counts as a provider).
 */
export function providerIdentity(p) {
  const s = String(p?.provider ?? "").trim().toLowerCase();
  if (!s) return null;
  return rpcProviderKey(s) ?? rpcProviderKey(`https://${s}`) ?? s;
}
const HEX_BYTES_RE = /^0x(?:[0-9a-f]{2})*$/i;
const QUANTITY_RE = /^0x[0-9a-f]{1,64}$/i;
/**
 * R2: one pinned read's classification — a pure MAPPING of the shared classifyProviderOutcome (#842), never a rule of
 * its own. `outcome` = { ok: true, value } | { ok: false, error }; `pinConfirmed` = quorum.confirmPin(p) succeeded after
 * the reply landed (R1). Returns { answer: false, why } (why = the shared closed-list reason: PIN_UNCONFIRMED,
 * PIN_REFUSED, NETWORK, TIMEOUT, RATE_LIMITED, HTTP_<status>, ALL_ENDPOINTS, ...), else { answer: true, kind: "RESULT",
 * value } or { answer: true, kind: "ERROR", code, message, data } (the shared answerErrorOf form; hex data lower-cased).
 */
export function classifyPinnedReply(outcome, { pinConfirmed }) {
  const shared = outcome?.ok === true ? { ok: true, result: outcome.value } : { ok: false, error: outcome?.error };
  const c = classifyProviderOutcome({ ...shared, pinConfirmed: pinConfirmed === true });
  if (c.kind === "NO_ANSWER") return { answer: false, why: c.reason };
  if (!("error" in c)) return { answer: true, kind: "RESULT", value: c.value };
  const data = typeof c.error.data === "string" ? (HEX_BYTES_RE.test(c.error.data) ? c.error.data.toLowerCase() : c.error.data) : null;
  return { answer: true, kind: "ERROR", code: c.error.code ?? null, message: String(c.error.message ?? ""), data };
}
/** R2 SIM: an answer's comparison key (identical keys = byte-identical answers). */
const simKey = (a) => {
  if (a.kind === "RESULT") return typeof a.value === "string" && HEX_BYTES_RE.test(a.value) ? `SUCCESS:${a.value.toLowerCase()}` : "MALFORMED";
  return a.data !== null ? `REVERT:${a.data}` : `ERROR:${String(a.code)}:${a.message}`;
};

/**
 * R1 + R2: one provider's raw reads at the pin's hash (the probe, the estimate and, for R5, the under-approved pull
 * probe), all in flight together, then quorum.confirmPin(p) after every one landed; each reply classified.
 * -> { id, sim, gas, pull } (each a classifyPinnedReply result; pull null without a pull probe).
 */
async function pinnedRepliesOn(quorum, p, probe, live, under) {
  const tag = { blockHash: quorum.head.hash, requireCanonical: true };
  const settle = (method, tx) => Promise.resolve().then(() => p.call(method, [tx, tag])).then((value) => ({ ok: true, value }), (error) => ({ ok: false, error }));
  const [sim, gas, pull] = await Promise.all([settle("eth_call", probe), settle("eth_estimateGas", live), under ? settle("eth_call", under) : null]);
  const pinConfirmed = await Promise.resolve().then(() => quorum.confirmPin(p)).then(() => true, () => false);
  const cls = (o) => (o === null ? null : classifyPinnedReply(o, { pinConfirmed }));
  return { id: providerIdentity(p), sim: cls(sim), gas: cls(gas), pull: cls(pull) };
}
const distinct = (rows) => new Set(rows.map((r) => r.id).filter((id) => id !== null)).size;

/**
 * R1 + R2 (+ R5 with `pullProbe`: the same call with step `pullStep` approving the sized pull - 1) over every pinned
 * provider in parallel -> { actual, gasEstimate, gasEstimates } or throws its refusal. `pullStep` (default 0n, the Aave
 * liquidationCall) is the index of the step whose pull is measured (#848: Compound's buyCollateral follows the absorb).
 */
export async function simulateOnQuorum(quorum, { executor, operator, binding, pullProbe = null, pullStep = 0n }) {
  if (typeof pullStep !== "bigint" || pullStep < 0n) throw refuse("INVALID_INPUT", "pullStep must be a step index (bigint >= 0)");
  if (typeof quorum?.confirmPin !== "function" || typeof quorum?.head?.hash !== "string" || !Array.isArray(quorum?.scanProviders)) {
    throw refuse("SIM_QUORUM_UNMET", "no pinned scan quorum (scanProviders / confirmPin / head hash)");
  }
  const probe = { from: operator, to: executor, data: binding.encode(MAXU), gas: SIM_GAS };
  const live = { from: operator, to: executor, data: binding.encode(1n) };
  const under = pullProbe ? { from: operator, to: executor, data: pullProbe.encode(MAXU), gas: SIM_GAS } : null;
  const got = await Promise.all(quorum.scanProviders.map((p) => pinnedRepliesOn(quorum, p, probe, live, under)));
  const sims = got.filter((g) => g.sim.answer).map((g) => ({ id: g.id, key: simKey(g.sim) }));
  if (distinct(sims) < 2) throw refuse("SIM_QUORUM_UNMET", `${distinct(sims)} distinct provider(s) answered the simulation at the pin's hash, 2 required`, { detail: { distinctProviders: distinct(sims) } });
  if (sims.some((s) => s.key !== sims[0].key || s.key === "MALFORMED")) {
    throw refuse("SIM_PROVIDER_DISAGREEMENT", `${sims.length} confirmed simulation answers differ`, { detail: { answers: sims.length, distinctAnswers: new Set(sims.map((s) => s.key)).size } });
  }
  const key = sims[0].key;
  const first = got.find((g) => g.sim.answer).sim; // R4 detail: closed-form facts of the agreed answer only
  if (key.startsWith("SUCCESS:")) throw refuse("SIM_UNEXPECTED_SUCCESS", "the minProfit = MAX probe did not revert");
  if (key.startsWith("ERROR:")) throw refuse("SIM_REVERTED", "every confirmed provider answered the same JSON-RPC error without revert data", { detail: Number.isSafeInteger(first.code) ? { rpcErrorCode: first.code } : {} });
  const data = key.slice(7);
  const d = data === "0x" ? null : decodeV3Revert(data);
  if (!(d?.name === "InsufficientProfit" && d.args[1] === MAXU)) throw refuse("SIM_REVERTED", d?.name ?? (data === "0x" ? "NO_DATA" : "UNDECODED"), { detail: { revertSelector: revertSelectorOf(data) } });
  if (pullProbe) {
    const pulls = got.filter((g) => g.pull?.answer).map((g) => ({ id: g.id, key: simKey(g.pull) }));
    if (distinct(pulls) < 2) throw refuse("SIM_QUORUM_UNMET", `${distinct(pulls)} distinct provider(s) answered the pull probe at the pin's hash, 2 required`, { detail: { distinctProviders: distinct(pulls) } });
    if (pulls.some((x) => x.key !== pulls[0].key || x.key === "MALFORMED")) throw refuse("SIM_PROVIDER_DISAGREEMENT", `${pulls.length} confirmed pull-probe answers differ`, { detail: { answers: pulls.length, distinctAnswers: new Set(pulls.map((x) => x.key)).size } });
    const u = pulls[0].key.startsWith("REVERT:0x") && pulls[0].key.length > 9 ? decodeV3Revert(pulls[0].key.slice(7)) : null;
    if (!(u?.name === "StepFailed" && u.args[0] === pullStep)) {
      throw refuse("SIM_PULL_MISMATCH", `with step ${pullStep} approving the sized pull - 1 the simulation did not fail at step ${pullStep}: the protocol pulls less than sized`, { detail: { revertSelector: revertSelectorOf(pulls[0].key.startsWith("REVERT:") ? pulls[0].key.slice(7) : null) } });
    }
  }
  const gases = got.filter((g) => g.gas.answer).map((g) => ({ id: g.id, a: g.gas }));
  if (distinct(gases) < 2) throw refuse("GAS_ESTIMATE_UNAVAILABLE", `${distinct(gases)} distinct provider(s) estimated gas at the pin's hash, 2 required`, { detail: { distinctProviders: distinct(gases) } });
  const odd = gases.filter(({ a }) => !(a.kind === "RESULT" && typeof a.value === "string" && QUANTITY_RE.test(a.value)));
  if (odd.length) {
    const rpcErr = odd.find(({ a }) => a.kind === "ERROR" && Number.isSafeInteger(a.code))?.a.code;
    throw refuse("GAS_ESTIMATE_MISMATCH", `${odd.length} of ${gases.length} confirmed eth_estimateGas answers are not a gas quantity`, { detail: { answers: gases.length, nonQuantity: odd.length, ...(rpcErr !== undefined ? { rpcErrorCode: rpcErr } : {}) } });
  }
  const est = gases.map(({ a }) => BigInt(a.value));
  const lo = est.reduce((x, y) => (y < x ? y : x));
  const hi = est.reduce((x, y) => (y > x ? y : x));
  if (hi * BPS > lo * (BPS + GAS_ESTIMATE_AGREE_BPS)) throw refuse("GAS_ESTIMATE_MISMATCH", `providers estimated ${lo} .. ${hi} gas at the pin's hash (more than ${GAS_ESTIMATE_AGREE_BPS} bp apart)`, { detail: { answers: gases.length, gasLow: lo, gasHigh: hi } });
  if (lo === 0n || hi > MAX_GAS_ESTIMATE) throw refuse("GAS_ESTIMATE_OUT_OF_RANGE", `providers estimated ${lo} .. ${hi} gas, outside (0, ${MAX_GAS_ESTIMATE}]`, { detail: { gasLow: lo, gasHigh: hi } });
  return { actual: d.args[0], gasEstimate: hi, gasEstimates: est.length };
}

/**
 * R3 (pure, exact BigInt): proceeds (profitWei, already rounded DOWN) less costs rounded UP; the bid is
 * computeKeeperPriorityBid (its tip x gas limit is what is charged). Throws INVALID_INPUT unless
 * settings.minNetProfitWei > 0. -> { gasUnits, gasCostWei, netProfitWei, status, [priorityBidWei,
 * maxPriorityFeePerGasWei, netAfterBidWei] } with status SIMULATED_READY / GAS_EXCEEDS_PROFIT / the bid rule's refusal.
 */
export function planEconomics({ profitWei, gasEstimate, baseFeeWei, settings }) {
  assertMinNet(settings);
  for (const [k, v] of [["profitWei", profitWei], ["gasEstimate", gasEstimate], ["baseFeeWei", baseFeeWei]]) {
    if (typeof v !== "bigint" || v < 0n) throw refuse("INVALID_INPUT", `${k} must be a non-negative bigint`);
  }
  if (gasEstimate === 0n || gasEstimate > MAX_GAS_ESTIMATE) throw refuse("INVALID_INPUT", `gasEstimate must be in (0, ${MAX_GAS_ESTIMATE}]`);
  const gasUnits = ceilDiv(gasEstimate * GAS_HEADROOM_BPS, BPS);
  const gasCostWei = gasUnits * baseFeeWei;
  const netProfitWei = profitWei - gasCostWei;
  const out = { gasUnits, gasCostWei, netProfitWei };
  if (netProfitWei <= 0n) return { ...out, status: "GAS_EXCEEDS_PROFIT" };
  const bid = computeKeeperPriorityBid({ netProfitWei, gasUnits, baseFeeWei, bidShareBps: settings.bidShareBps, minNetProfitWei: settings.minNetProfitWei, maxTxCostCapWei: settings.maxTxCostCapWei });
  const priced = { ...out, priorityBidWei: bid.priorityBidWei, maxPriorityFeePerGasWei: bid.maxPriorityFeePerGasWei, netAfterBidWei: bid.netAfterBidWei };
  if (!bid.shouldSend) return { ...priced, status: bid.reason };
  // (the bid rule already refuses net after bid < min; restated here so R3 holds whatever the rule's version)
  return { ...priced, status: bid.netAfterBidWei >= settings.minNetProfitWei ? "SIMULATED_READY" : "BELOW_MIN_NET_PROFIT" };
}
function assertMinNet(settings) {
  if (typeof settings?.minNetProfitWei !== "bigint" || settings.minNetProfitWei <= 0n) throw refuse("INVALID_INPUT", "settings.minNetProfitWei must be a bigint > 0");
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
  if (amountOut < quote.required) throw refuse("QUOTE_SHORTFALL", `quote ${amountOut} < repayment + minProfit ${quote.required}`, { quote });
  if (!executor) throw refuse("EXECUTOR_NOT_CONFIGURED", `KEEPER_EXECUTOR_V3_ADDRESS_${chainId} is not set`, { quote });
  if (!operator) throw refuse("EXECUTOR_OPERATOR_UNSET", "executor.operator() is zero or unreadable", { quote });
  const binding = buildAaveV3LiquidationCall({
    executor, pool: deployment.pool, router: venue.router, borrower: c.borrower, debtAsset: z.debtAsset, collateralAsset: z.collateralAsset,
    debtToCover: p.debtToCover, flashAmount: p.borrowAmount, feeTier: best?.feeTier, debtUnitsPerEth: z.debtUnitsPerEth, minNetProfitWei: settings.minNetProfitWei,
  });
  const digest = calldataDigest(binding.data); // R4: the status file's only trace of the calldata
  // R5: the pull probe needs a 1-atom under-approval that is still > 0 (0 means "the live amount" to the executor)
  if (p.borrowAmount < 2n) throw refuse("SIM_PULL_UNPROVABLE", "a 1-atom repayment cannot be under-approved", { quote, extra: digest });
  const pullProbe = buildAaveV3LiquidationCall({
    executor, pool: deployment.pool, router: venue.router, borrower: c.borrower, debtAsset: z.debtAsset, collateralAsset: z.collateralAsset,
    debtToCover: p.debtToCover, flashAmount: p.borrowAmount, feeTier: best?.feeTier, debtUnitsPerEth: z.debtUnitsPerEth, minNetProfitWei: settings.minNetProfitWei, approveAmount: p.borrowAmount - 1n,
  });
  let sim;
  try {
    sim = await simulateOnQuorum(quorum, { executor, operator, binding, pullProbe });
  } catch (e) {
    throw Object.assign(e, { quote, extra: digest });
  }
  const baseFeeWei = quorum.head.baseFeePerGas; // R1: the pinned header's base fee
  const profitWei = debtUnitsToWei(sim.actual, z.debtUnitsPerEth); // R3: rounded DOWN
  const econ = planEconomics({ profitWei, gasEstimate: sim.gasEstimate, baseFeeWei, settings });
  const record = { executor, quote, ...digest, simulatedProfit: sim.actual, profitWei, gasEstimate: sim.gasEstimate, gasEstimates: sim.gasEstimates, ...econ };
  if (econ.status !== "SIMULATED_READY") return record;
  // the signer plan: never in keeper_status.json (non-enumerable), reachable only by the armed runner
  // R6: the id binds chain, borrower, both assets, the pinned block hash and the calldata keccak (the handoff journal
  // re-derives it from these very fields and refuses a plan whose id does not match: AAVE_PLAN_ID_UNBOUND)
  const borrower = String(c.borrower).toLowerCase();
  const debtAsset = String(z.debtAsset).toLowerCase();
  const collateralAsset = String(z.collateralAsset).toLowerCase();
  const id = aaveV3PlanId({ chainId, borrower, debtAsset, collateralAsset, pinHash: quorum.head.hash, calldataKeccak: digest.calldataKeccak });
  if (id === null) throw refuse("INVALID_INPUT", "the plan id cannot be bound (chain / addresses / pin hash)", { quote, extra: digest });
  return Object.defineProperty(record, "livePlan", {
    enumerable: false,
    value: Object.freeze({
      id, source: AAVE_V3_LIQUIDATION_SOURCE, chainId, kind: "V3", borrower, debtAsset, collateralAsset, calldataKeccak: digest.calldataKeccak,
      to: executor, data: binding.data, value: 0n, v3: binding, expectedProfitWei: econ.netProfitWei, priorityFeeHintWei: econ.maxPriorityFeePerGasWei,
      pricedAtBlock: quorum.head.number, pricedAtBlockHash: quorum.head.hash, pricedAtBaseFeeWei: baseFeeWei,
    }),
  });
}

/**
 * Per-chain execution planner the borrower scan calls after the sizer, on the same quorum: ({ quorum, chainId,
 * deployment, candidates (with .sizing) }) -> { results (one per candidate), timing: { quoteMs, simMs, execRounds } }.
 * Never throws once created. settings: keeperCascadeSettings (bidShareBps, minNetProfitWei > 0 (R3: else INVALID_INPUT
 * at creation), maxTxCostCapWei).
 */
export function createAaveV3ExecPlanner({ executors = new Map(), settings, clock = () => performance.now() }) {
  assertMinNet(settings); // R3: a minimum net of 0 would forward a break-even plan
  return async ({ quorum, chainId, deployment, candidates }) => {
    const t0 = clock();
    const todo = candidates.map((c) => (c.sizing?.status === "SIZED" && c.sizing.plan ? c : null));
    let results = candidates.map((c, i) => (todo[i] ? null : { status: "NOT_SIZED" }));
    const timing = { quoteMs: 0, simMs: 0, execRounds: 0 };
    if (!todo.some(Boolean)) return { results: results.map(execStatusRecord), timing };
    const venue = UNIV3_VENUES[chainId];
    const executor = executors.get(chainId) ?? null;
    try {
      if (!venue) throw refuse("CHAIN_UNSUPPORTED", `no verified Uniswap V3 venue for chain ${String(chainId).slice(0, 12)}`);
      const shared = [{ target: venue.router, fn: FN.factory }, { target: venue.quoter, fn: FN.factory }, ...(executor ? [{ target: executor, fn: FN.operator }] : [])];
      const perCand = (c) => (c.sizing.collateralAsset === c.sizing.debtAsset ? [] : UNIV3_FEE_TIERS.map((f) => ({
        target: venue.quoter, fn: FN.quote, args: [c.sizing.collateralAsset, c.sizing.debtAsset, c.sizing.plan.collateralSeized, f, 0n],
      })));
      // R2 (round 2, Codex F2): strictAnswers — one provider's JSON-RPC error answer on either batch refuses it
      const quoteOpts = { mismatchCode: "QUOTE_STATE_MISMATCH", strictAnswers: true };
      const wiringOpts = { mismatchCode: "WIRING_STATE_MISMATCH", strictAnswers: true };
      const [s, ...qs] = await Promise.allSettled([quorum.callMany(shared, wiringOpts), ...todo.map((c) => (c ? quorum.callMany(perCand(c), quoteOpts) : Promise.resolve([])))]);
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
          return asRefusal(e, { ...(e?.quote ? { quote: e.quote } : {}), ...(e?.extra ?? {}) });
        }
      }));
      if (executor && op) Object.assign(timing, { simMs: clock() - t1, execRounds: 2 });
    } catch (e) {
      results = results.map((r) => r ?? asRefusal(e));
    }
    return { results: results.map(execStatusRecord), timing }; // R4: every record through the ONE builder
  };
}

/** The armed runner's view: every SIMULATED_READY signer plan in one discovery status (chains in order). */
export function aaveV3LivePlans(status) {
  return (status?.chains ?? []).flatMap((ch) => (ch.candidates ?? []).map((c) => c.execution?.livePlan).filter(Boolean));
}
