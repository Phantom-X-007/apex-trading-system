/**
 * APEX OEV P2 (Lane B) — Chainlink SVR oracle-update opportunity evaluator for Aave v3 (Ethereum Core). READ-ONLY and
 * DISARMED (LIVE_BROADCAST_CAPABLE = false): no key, no signer import, no send, no env flag; the output holds no signer
 * plan. Backrun only: every option prices a tx placed AFTER the SVR update. Library only: no runner imports it.
 * Input: a decodeSvrHint trigger (svr_mevshare_listener.mjs, P1: { kind, chainId, aggregator, answer,
 * observationsTimestamp, stateBlock, blockTarget: { block, maxBlock }, hintHash }), the EXACT `forward(to, data)`
 * calldata of the hinted SVR tx (`forwardData`), the Aave v3 borrower index (#830) and the scan's openScanQuorum (the pin).
 * Wiring (checked at block 26590124 on publicnode + tenderly, byte-identical): AaveOracle.getSourceOfAsset of each `direct`
 * reserve = its feed's SECONDARY proxy, whose aggregator() = the pinned DualAggregator ("DualAggregator 1.0.0"); re-read at
 * every pin (FEED_MAPPING_CHANGED). Capped adapters (wstETH, weETH, rETH, cbETH, osETH, ETHx, rsETH, ezETH; LBTC, eBTC;
 * USDC) read the same proxies: their new prices are READ under the override (getAssetsPrices), never modelled.
 * DualAggregator (Sourcify full match, solc 0.8.24 storageLayout): s_hotVars slot 13 (latestAggregatorRoundId bits 48-79,
 * latestSecondaryRoundId 80-111, isLatestSecondary bit 240); s_transmissions mapping slot 17 (answer int192 bits 0-191,
 * observationsTimestamp 192-223, recordedTimestamp 224-255). transmitSecondary of a new report runs _report: round L+1 =
 * (answer, T, block.timestamp), latestSecondaryRoundId = L+1, which the secondary proxy reads. The override writes that.
 *
 * OEV_EVAL_RULES (the #833 / #842 / #874 review rules applied to this evaluator; the ONE place they are written down,
 * cited by number below; the #833 planner's EXEC_PLAN_RULES in aave_v3_liquidation_exec.mjs still govern its own part):
 *   R1 PIN      Every read, simulation and gas estimate is at the scan quorum's pinned block HASH (EIP-1898
 *               requireCanonical): the views through quorum.callMany (each provider's pinned Multicall3 batch attests the
 *               pinned header), the DualAggregator storage word and the batch pull probes as raw reads tagged with the
 *               hash whose replies count only when quorum.confirmPin(p) succeeds AFTER they arrived; the base fee is
 *               the pinned header's.
 *   R2 ANSWERS  No classification rule of its own: every raw reply goes through classifyPinnedReply (#833, a thin map
 *               of the shared classifyProviderOutcome, #842). A well-formed JSON-RPC error at any HTTP status is an
 *               answer; all answers must agree (an error answer never agrees with a result); >= 2 DISTINCT providers
 *               (providerIdentity = the repo's rpcProviderKey). EVERY callMany this module issues, and every one the
 *               #832 / #833 readers issue on its behalf (a strict quorum view), runs with strictAnswers: true, so one
 *               provider's error answer on a batch refuses it.
 *   R3 ROUNDING Exact BigInt. Costs round UP (gas units = ceil(estimate x 1.2) by #833's planEconomics, for singles and
 *               batches alike), proceeds round DOWN (debtUnitsToWei floors). An option is offered only when its net
 *               before bid >= settings.minNetProfitWei, which must be > 0 (INVALID_INPUT at creation otherwise).
 *   R4 STATUS   One builder, oevStatusRecord, produces every record this module returns: closed-list codes
 *               (OEV_STATUS_CODES, anything else EVAL_ERROR), whitelisted bigint / count / address / hash fields, and
 *               calldata as keccak + byte length only (calldataKeccak / calldataBytes per option, the report's too).
 *               No free-text field exists; no provider-supplied text, no raw calldata, no signer plan.
 *   R5 AMOUNTS  The flash loan is the sum of the sized ACTUAL repayments and each liquidation step approves exactly its
 *               own repayment (never debtToCover). Singles are measured by #833 (the under-approved pull probe); a batch
 *               is measured here: per item, the same call with that item's step approving its repayment - 1 must fail at
 *               that item's step (StepFailed(step)) on every confirmed answer, else SIM_PULL_MISMATCH.
 *   R6 ONCE     Nothing here is handed to live.execute: the output carries no livePlan (#833's non-enumerable signer form
 *               is never copied) and no runner imports this module. A later phase that forwards an OEV plan must route it
 *               through aave_v3_handoff_journal.mjs (the one durable look-up-first journal; no second journal).
 *   R7 BUCKETS  Never in the live.execute critical path (no runner wiring). Every scanned borrower lands in exactly one
 *               bucket: ready (in an offered option), refused (a closed code) or dead (not liquidatable after the
 *               update); affected.buckets counts them (ready + refused + dead == scanned). An unreadable borrower
 *               (a reverted / undecodable row, a failed position read, one cut by a cap) is refused and the status is
 *               DEGRADED, never OK.
 *   R8 INPUTS   Every input and provider value has its JSON type checked before any pattern; provider text is never
 *               String()-ed (providerText at the shared layer, and no text is kept here at all). The evaluator never
 *               throws: every failure is a status.
 *   R9 NO STAND-INS  No configured or cached value stands in for a pinned read: the feed mapping, min/max answer, the
 *               operator, prices, HF and every eligibility threshold come from this pin; the cached reserve catalog only
 *               says which calls to make, is re-verified at every pin by #832, and is dropped when it changed.
 *   OEV         The opportunity is evaluated only on the exact report received: forwardData is decoded STRICTLY
 *               (svr_report_abi.mjs, the aggregator's own encoding rules); its target must be the trigger's aggregator,
 *               its median and observationsTimestamp must equal the trigger's, and the override is built from the
 *               decoded report (REPORT_* refusals). The pre-state is the pin (REPORT_ALREADY_ONCHAIN when either view
 *               already has it). The record binds the report digest and the pin hash, so a bid can name exactly what
 *               it was derived from. No flag turns anything on: there is nothing to turn on.
 * Per trigger (every refusal is a named code):
 *   CHECK    TRIGGER_INVALID, FEED_UNMAPPED, REPORT_*, PIN_STALE (pin < stateBlock), TRIGGER_EXPIRED (pin >= maxBlock)
 *   READ     1 round: both views' latestRoundData, min/maxAnswer, wiring, operator, every borrower's getUserAccountData
 *            (>= 2 providers byte-identical), slot 13 (eth_getStorageAt, R1/R2). A view at or past the report's
 *            observationsTimestamp -> REPORT_ALREADY_ONCHAIN (hints can arrive after another transmitter landed it)
 *   OVERRIDE 1 round under the override: secondary view (SIM_OVERRIDE_INEFFECTIVE), prices, getUserAccountData of every
 *            prefiltered borrower; with it the positions (#832) of the 64 lowest HF (+1 round for any other it flips).
 *            Prefilter: HF_new >= HF_old x min(O,N)/max(O,N) when each changed price moves within O->N (+1 bps rounding,
 *            else PRICE_RATIO_OUT_OF_BOUND), so HF_old x lo < 1e18 x hi x (1 + 10 bps) keeps every flip
 *   MODEL    exact v3.8 HF (pure): == the pinned read at old prices (MODEL_MISMATCH), == the overridden read at new prices
 *            (SIM_MODEL_MISMATCH); liquidatable iff debt > 0 and HF < 1e18; sized by #832 (v3.8) at the new prices
 *   SIMULATE #833 quote + executor simulation, override on every provider's eth_call / eth_estimateGas (2 must agree);
 *            then per debt asset ONE batch (flash the sum, liquidate + swap each), kept when it beats its best single
 * Output: `options` ranked by expectedNetBeforeBidWei ({ kind, borrowers, gasUnits, calldataKeccak, calldataBytes }) for P3.
 */
import { SafetyError, defineFn, keccak256 } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { GET_USER_ACCOUNT_DATA_FN } from "./aave_v3_borrower_scan.mjs";
import { AAVE_V3_PERIPHERY, loadAaveV3Catalog, planAaveV3Candidate, readAaveV3SizingInputs, selectAaveV3Pair } from "./aave_v3_liquidation_inputs.mjs";
import {
  EXEC_STATUS_CODES, FN as XFN, LIQUIDATION_CALL_SIG, UNIV3_VENUES, calldataDigest, classifyPinnedReply, createAaveV3ExecPlanner, planEconomics,
  providerIdentity, revertSelectorOf, simulateOnQuorum as simulate,
} from "./aave_v3_liquidation_exec.mjs";
import { FLASH_KIND, MODE_CALL, STEP_BUILDERS, bindV3Call, decodeV3Revert, encodeFunctionCall } from "./executor_v3_encoder.mjs";
import { debtUnitsToWei } from "./flashloan_cascade_planner.mjs";
import { AbiError, SVR_TRANSMIT_SECONDARY_SELECTOR, decodeForwardCall, decodeMedianReport, decodeTransmitSecondary, selectorOf } from "./svr_report_abi.mjs";

export const LIVE_BROADCAST_CAPABLE = false;
export const OEV_EVAL_SCHEMA = "apex.keepers_evm.oev_opportunity_eval.v2";
export const DUAL_AGGREGATOR_SLOTS = Object.freeze({ hotVars: 13n, transmissions: 17n });
export const MAX_AFFECTED = 64; // positions read and modelled per round (lowest HF first, then any the override flips)
export const MAX_PREFILTERED = 512; // getUserAccountData under the override
export const MAX_BATCH = 16; // the executor's MAX_STEPS 32 / (liquidation + swap)
export const PREFILTER_SLACK_BPS = 10n;
export const MAX_FORWARD_BYTES = 32_768; // the P1 listener's own callData bound
const [WAD, MAXU, M32, BPS] = [10n ** 18n, (1n << 256n) - 1n, (1n << 32n) - 1n, 10_000n];
const ZERO = "0x0000000000000000000000000000000000000000";
const SIM_GAS = "0x1c9c380"; // 30M, as #833's probes

const feed = (name, secondaryProxy, direct) => Object.freeze({ feed: name, secondaryProxy, direct: Object.freeze(direct) });
/** chainId -> SVR DualAggregator -> { feed path, the secondary proxy AaveOracle reads, reserves priced at the answer }. */
export const SVR_AAVE_V3_FEEDS = Object.freeze({
  1: Object.freeze({
    "0x7c7fdfca295a787ded12bb5c1a49a8d2cc20e3f8": feed("eth-usd-svr", "0x5424384b256154046e9667ddfaaa5e550145215e", ["0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"]),
    "0xdc715c751f1cc129a6b47fedc87d9918a4580502": feed("btc-usd-svr", "0xb41e773f507f7a7ea890b1afb7d2b660c30c8b0a", [
      "0x18084fba666a33d37592fa2633fd49a74dd93a88", "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf", "0xc96de26018a54d51c097160568752c4e3bd6c364",
      "0xb0f70c0bd6fd87dbeb7c10dc692a2a6106817072", "0x72dfb2e44f59c5ad2bafe84314e5b99a7cd5075e"]), // tBTC, cbBTC, FBTC, BTC.b, cirBTC
    "0x64c67984a458513c6bab23a815916b1b1075cf3a": feed("link-usd-svr", "0xc7e9b623ed51f033b32ae7f1282b1ad62c28c183", ["0x514910771af9ca656af840dff83e8264ecf986ca"]),
    "0xcd07b31d85756098334eddc92de755deae8fe62f": feed("aave-usd-svr", "0xf02c1e2a3b77c1cacc72f72b44f7d0a4c62e4a85", ["0x7fc66500c84a76ad7e9c93437bfc5ac33e2ddae9"]),
    "0xcc31418a98f7afc4a9e2f8ea8fa6cbd4dbb4c9f7": feed("usdc-usd-svr", "0xea674bbc33ae708bc9eb4ba348b04e4eb55b496b", []), // USDC: capped adapter only
  }),
});
export const FN = Object.freeze({
  roundData: defineFn("latestRoundData()", [], ["uint80", "int256", "uint256", "uint256", "uint80"]), aggregator: defineFn("aggregator()", [], ["address"]),
  minAnswer: defineFn("minAnswer()", [], ["int256"]), maxAnswer: defineFn("maxAnswer()", [], ["int256"]),
  source: defineFn("getSourceOfAsset(address)", ["address"], ["address"]), prices: defineFn("getAssetsPrices(address[])", [{ array: "address" }], [{ array: "uint256" }]),
});

/** R7: a borrower record's status codes that mean "could not be read" (refused, and the cycle is DEGRADED). */
export const OEV_UNREADABLE_CODES = Object.freeze(new Set(["BORROWER_UNREADABLE", "POSITION_UNREADABLE", "PREFILTER_TRUNCATED", "MODEL_CAP_EXCEEDED"]));
/** R4: the closed list of every status a record of this module may carry (anything else becomes EVAL_ERROR). */
export const OEV_STATUS_CODES = Object.freeze(new Set([
  ...EXEC_STATUS_CODES, ...OEV_UNREADABLE_CODES,
  "OK", "DEGRADED", "EVAL_ERROR", "TRIGGER_INVALID", "FEED_UNMAPPED", "PIN_STALE", "TRIGGER_EXPIRED",
  "REPORT_CALLDATA_MISSING", "REPORT_OVERSIZE", "REPORT_ABI_INVALID", "REPORT_NOT_TRANSMIT_SECONDARY", "REPORT_OBSERVATIONS_UNSORTED",
  "REPORT_AGGREGATOR_MISMATCH", "REPORT_TRIGGER_MISMATCH", "REPORT_ALREADY_ONCHAIN",
  "ONCHAIN_READ_FAILED", "FEED_MAPPING_CHANGED", "ANSWER_OUT_OF_RANGE", "ORACLE_ANSWER_INVALID", "AGGREGATOR_STATE_INVALID",
  "SIM_OVERRIDE_INEFFECTIVE", "SIM_PRICES_UNREADABLE", "PRICE_RATIO_OUT_OF_BOUND", "SIM_MODEL_MISMATCH", "MODEL_MISMATCH",
  "NOT_LIQUIDATABLE", "LIQUIDATABLE", "BECOMES_LIQUIDATABLE", "KEPT", "NOT_BETTER_THAN_SINGLE", "BATCH_ERROR",
  // #832 sizing / reads (aave_v3_liquidation_inputs.mjs)
  "AAVE_CATALOG_CHANGED", "AAVE_WIRING_CHANGED", "EMODE_UNKNOWN", "FLASHLOAN_DISABLED", "FLASHLOAN_NO_CAPACITY", "FLASHLOAN_CAPACITY_SHORT",
  "COLLATERAL_LIQUIDITY_SHORT", "MUST_NOT_LEAVE_DUST", "ORACLE_NET_NOT_POSITIVE", "NO_LIQUIDATABLE_PAIR", "ORACLE_BASE_UNIT_UNSUPPORTED",
  "ORACLE_PRICES_LENGTH_MISMATCH", "ORACLE_PRICE_ZERO", "WETH_PRICE_ZERO", "POOL_REVISION_UNSUPPORTED", "RESERVE_DECIMALS_MISMATCH",
  "SIZING_FIELD_MISSING", "SIZING_SEARCH_BUDGET", "SIZING_STATE_MISMATCH",
]));

const refuse = (code, msg) => new SafetyError(code, msg);
const hex32 = (v) => `0x${v.toString(16).padStart(64, "0")}`;
const ADDRESS_RE = /^0x[0-9a-f]{40}$/;
const HASH_RE = /^0x[0-9a-f]{64}$/;
const HEX_BYTES_RE = /^0x(?:[0-9a-fA-F]{2})*$/;
const QUANTITY_RE = /^0x[0-9a-fA-F]{1,64}$/;
const isStr = (x, re) => typeof x === "string" && re.test(x); // R8: the JSON type first, then the pattern
const isSafeNat = (x) => Number.isSafeInteger(x) && x >= 0;
const hashHex = (data) => keccak256(Buffer.from(data.slice(2), "hex"));
const byNet = (a, b) => (a.expectedNetBeforeBidWei !== b.expectedNetBeforeBidWei ? (a.expectedNetBeforeBidWei > b.expectedNetBeforeBidWei ? -1 : 1) : a.calldataKeccak < b.calldataKeccak ? -1 : 1);
const codeOf = (e) => (typeof e?.code === "string" && OEV_STATUS_CODES.has(e.code) ? e.code : "EVAL_ERROR");

/** Pure: a decodeSvrHint trigger -> typed fields, or throws TRIGGER_INVALID / FEED_UNMAPPED. R8: types before patterns. */
export function validateSvrTrigger(t) {
  const isObj = t !== null && typeof t === "object" && !Array.isArray(t);
  const bt = isObj && t.blockTarget !== null && typeof t.blockTarget === "object" ? t.blockTarget : null;
  const ok = isObj && t.kind === "svr_oracle_update" && Number.isSafeInteger(t.chainId) && isStr(t.answer, /^-?\d{1,58}$/) && isStr(t.aggregator, ADDRESS_RE) && bt !== null
    && [t.observationsTimestamp, t.stateBlock, bt.block, bt.maxBlock].every(Number.isSafeInteger) && t.observationsTimestamp > 0
    && BigInt(t.observationsTimestamp) <= M32 && t.stateBlock < bt.block && bt.block <= bt.maxBlock
    && (t.hintHash === undefined || t.hintHash === null || isStr(t.hintHash, HASH_RE));
  if (!ok || BigInt(t.answer) <= 0n) throw refuse("TRIGGER_INVALID", "not a decodeSvrHint trigger with a positive answer and a block window");
  const f = Object.hasOwn(SVR_AAVE_V3_FEEDS, t.chainId) && Object.hasOwn(SVR_AAVE_V3_FEEDS[t.chainId], t.aggregator) ? SVR_AAVE_V3_FEEDS[t.chainId][t.aggregator] : null;
  if (!f) throw refuse("FEED_UNMAPPED", "no verified Aave v3 reserve mapping for the trigger's aggregator on its chain");
  return { chainId: t.chainId, aggregator: t.aggregator, feed: f, answer: BigInt(t.answer), observationsTimestamp: BigInt(t.observationsTimestamp), stateBlock: BigInt(t.stateBlock), block: BigInt(bt.block), maxBlock: BigInt(bt.maxBlock), hintHash: t.hintHash ?? null };
}

/**
 * Pure (OEV rule): the EXACT forward(aggregator, transmitSecondary(...)) calldata of the hinted tx, decoded strictly
 * (svr_report_abi.mjs: the aggregator's own length / offset / padding rules) and bound to the validated trigger `t`.
 * -> { answer, observationsTimestamp, observationCount, calldataKeccak, calldataBytes } or throws a REPORT_* refusal.
 */
export function decodeSvrReportFor(forwardData, t) {
  if (!isStr(forwardData, HEX_BYTES_RE) || forwardData.length < 10) throw refuse("REPORT_CALLDATA_MISSING", "no forward() calldata for the hinted SVR update");
  const cd = Buffer.from(forwardData.slice(2), "hex");
  if (cd.length > MAX_FORWARD_BYTES) throw refuse("REPORT_OVERSIZE", `forward() calldata of ${cd.length} bytes`);
  let to, inner, rep, d;
  try {
    if (selectorOf(cd) !== "0x6fadcf72") throw new AbiError("not forward(address,bytes)");
    ({ to, inner } = decodeForwardCall(cd, { strict: true }));
    if (selectorOf(inner) !== SVR_TRANSMIT_SECONDARY_SELECTOR) throw refuse("REPORT_NOT_TRANSMIT_SECONDARY", "the forwarded call is not transmitSecondary");
    rep = decodeTransmitSecondary(inner, { strict: true }).report;
    d = decodeMedianReport(rep, { strict: true });
  } catch (e) {
    if (e instanceof SafetyError) throw e;
    throw refuse("REPORT_ABI_INVALID", "the forward / transmitSecondary / report encoding is not the aggregator's");
  }
  if (d.unsorted) throw refuse("REPORT_OBSERVATIONS_UNSORTED", "the aggregator reverts on unsorted observations");
  if (to !== t.aggregator) throw refuse("REPORT_AGGREGATOR_MISMATCH", "the forwarded call targets another aggregator than the trigger's");
  const answer = d.observations[d.observations.length >> 1]; // OCR2Aggregator: observations[length / 2]
  const observationsTimestamp = BigInt(d.observationsTimestamp);
  if (answer !== t.answer || observationsTimestamp !== t.observationsTimestamp) throw refuse("REPORT_TRIGGER_MISMATCH", "the report's median / observationsTimestamp differ from the trigger's");
  return { answer, observationsTimestamp, observationCount: d.observations.length, ...calldataDigest(forwardData) };
}

/** Pure: the eth_call state override that publishes (answer, T) as DualAggregator._report would (transmitSecondary). */
export function dualAggregatorOverride({ aggregator, hotVars, answer, observationsTimestamp, recordedTimestamp }) {
  const round = ((hotVars >> 48n) & M32) + 1n;
  if (round > M32 || hotVars > MAXU || recordedTimestamp > M32) throw refuse("AGGREGATOR_STATE_INVALID", "round id or timestamp outside uint32");
  const hot = (hotVars & ~((M32 << 48n) | (M32 << 80n) | (0xffn << 240n))) | (round << 48n) | (round << 80n) | (1n << 240n);
  const tx = BigInt.asUintN(192, answer) | (observationsTimestamp << 192n) | (recordedTimestamp << 224n);
  const slot = hashHex(`0x${hex32(round).slice(2)}${hex32(DUAL_AGGREGATOR_SLOTS.transmissions).slice(2)}`);
  return { round, stateOverride: { [aggregator]: { stateDiff: { [hex32(DUAL_AGGREGATOR_SLOTS.hotVars)]: hex32(hot), [slot]: hex32(tx) } } } };
}

/**
 * Pure, exact: GenericLogic.calculateUserAccountData (aave-v3-origin feat/V3.8 @ aedc9dd4, :63-180) on #832's market and
 * user reads. Collateral floor(balance x price / unit), debt mulDivCeil, HF = wadDiv(sum(collateral x LT), debt) / 1e4.
 */
export function accountDataV38({ market, user, prices }) {
  const em = user.eMode === 0n ? null : market.eModes.get(Number(user.eMode));
  if (user.eMode !== 0n && !em) throw refuse("EMODE_UNKNOWN", `eMode ${user.eMode} is not in the catalog`);
  let coll = 0n, debt = 0n, ltSum = 0n;
  market.reserves.forEach((r, i) => {
    const { coll: a, debt: d } = user.balances[i];
    const v = (user.config >> (2n * r.id + 1n)) & 1n ? (a * prices[i]) / r.unit : 0n; // isUsingAsCollateral: floor
    [coll, ltSum] = [coll + v, ltSum + v * (em && ((em.bitmap >> r.id) & 1n) ? em.lt : r.cfg.liquidationThreshold)];
    if ((user.config >> (2n * r.id)) & 1n) debt += (d * prices[i] + r.unit - 1n) / r.unit;
  });
  return { totalCollateralBase: coll, totalDebtBase: debt, healthFactor: debt === 0n ? MAXU : (ltSum * WAD + debt / 2n) / debt / BPS };
}

/**
 * Pure: borrowers that can reach HF < 1 when the feed moves from `oldAnswer` to `newAnswer` (lowest HF first), the
 * readable ones the move cannot flip (`dead`), and the unreadable rows (`unreadable`: refused, R7). The cap cuts
 * `truncated` (refused too).
 */
export function prefilterAffected({ rows, borrowers, oldAnswer, newAnswer }) {
  const [lo, hi] = oldAnswer < newAnswer ? [oldAnswer, newAnswer] : [newAnswer, oldAnswer];
  const hits = [];
  const dead = [];
  const unreadable = [];
  rows.forEach((r, i) => {
    if (!r.ok) unreadable.push(borrowers[i]);
    else if (r.value[1] > 0n && r.value[5] * lo * BPS < WAD * hi * (BPS + PREFILTER_SLACK_BPS)) hits.push({ borrower: borrowers[i], row: r.value });
    else dead.push(borrowers[i]);
  });
  hits.sort((a, b) => (a.row[5] !== b.row[5] ? (a.row[5] < b.row[5] ? -1 : 1) : a.borrower < b.borrower ? -1 : 1));
  return { affected: hits.slice(0, MAX_PREFILTERED), truncated: hits.slice(MAX_PREFILTERED).map((h) => h.borrower), dead, unreadable };
}

/**
 * One executeFlashSteps for several borrowers sharing `debtAsset`: flash the sum of the sized ACTUAL repayments
 * (`flashAmount` = plan.borrowAmount, #832 round 3); per borrower liquidationCall(debtToCover request) whose step approves
 * exactly its own repayment (R5; `approveAt` = { index, amount } under-approves one item for the pull probe), then swap.
 * -> the bound call, with `liquidationSteps` (each item's step index).
 */
export function buildAaveV3BatchCall({ executor, pool, router, debtAsset, items, approveAt = null }) {
  for (const it of items) {
    if (typeof it.flashAmount !== "bigint" || it.flashAmount <= 0n || typeof it.debtToCover !== "bigint" || it.flashAmount > it.debtToCover) {
      throw refuse("FLASH_AMOUNT_INVALID", "each item's flashAmount must be its actual repayment, 0 < flashAmount <= debtToCover");
    }
  }
  if (approveAt !== null && !(typeof approveAt.amount === "bigint" && approveAt.amount > 0n && approveAt.amount <= items[approveAt.index]?.flashAmount)) {
    throw refuse("FLASH_AMOUNT_INVALID", "an under-approval must be in (0, the item's flashAmount]");
  }
  const liquidationSteps = [];
  const steps = items.flatMap((it, k) => {
    const same = it.collateralAsset === debtAsset;
    liquidationSteps.push(liquidationSteps.length ? liquidationSteps.at(-1) + (items[k - 1].collateralAsset === debtAsset ? 1 : 2) : 0);
    const amountIn = approveAt !== null && approveAt.index === k ? approveAt.amount : it.flashAmount;
    const liq = STEP_BUILDERS.raw({ target: pool, tokenIn: debtAsset, tokenOut: same ? undefined : it.collateralAsset, mode: MODE_CALL, amountIn,
      callData: encodeFunctionCall(LIQUIDATION_CALL_SIG, [it.collateralAsset, debtAsset, it.borrower, it.debtToCover, false]) });
    return same ? [liq] : [liq, STEP_BUILDERS.uniV3ExactInputSingle({ router, tokenIn: it.collateralAsset, tokenOut: debtAsset, fee: it.feeTier, recipient: executor })];
  });
  const binding = bindV3Call("FLASH_STEPS", { flashKind: FLASH_KIND.AAVE, provider: pool, loanToken: debtAsset, amount: items.reduce((s, it) => s + it.flashAmount, 0n), steps, profitToken: debtAsset, minProfit: 1n });
  return Object.assign(binding, { liquidationSteps });
}

/** R1 + R2: raw reads on every pinned provider, then confirmPin(p) after all of them landed; each reply classified. */
async function pinnedRawReads(quorum, reads) {
  return Promise.all(quorum.scanProviders.map(async (p) => {
    const outs = await Promise.all(reads.map(([method, params]) => Promise.resolve().then(() => p.call(method, params)).then((value) => ({ ok: true, value }), (error) => ({ ok: false, error }))));
    const pinConfirmed = await Promise.resolve().then(() => quorum.confirmPin(p)).then(() => true, () => false);
    return { id: providerIdentity(p), replies: outs.map((o) => classifyPinnedReply(o, { pinConfirmed })) };
  }));
}
/** R2: the agreed answer of read k (>= 2 distinct confirmed providers, all identical by `keyOf`), else its refusal. */
function agreedAnswer(got, k, { keyOf, quorumCode, mismatchCode, what }) {
  const answers = got.filter((g) => g.replies[k].answer).map((g) => ({ id: g.id, a: g.replies[k], key: keyOf(g.replies[k]) }));
  const distinct = new Set(answers.map((x) => x.id).filter((id) => id !== null)).size;
  if (distinct < 2) throw Object.assign(refuse(quorumCode, `${distinct} distinct provider(s) answered ${what} at the pin's hash, 2 required`), { detail: { distinctProviders: distinct } });
  if (answers.some((x) => x.key !== answers[0].key || x.key === "MALFORMED")) throw refuse(mismatchCode, `${answers.length} confirmed answers to ${what} differ`);
  return answers[0];
}
const replyKey = (a) => {
  if (a.kind === "RESULT") return typeof a.value === "string" && HEX_BYTES_RE.test(a.value) ? `SUCCESS:${a.value.toLowerCase()}` : "MALFORMED";
  return a.data !== null ? `REVERT:${a.data}` : `ERROR:${String(a.code)}:${a.message}`;
};
const storageKey = (a) => (a.kind === "RESULT" && isStr(a.value, QUANTITY_RE) ? `WORD:${BigInt(a.value).toString(16)}` : a.kind === "RESULT" ? "MALFORMED" : `ERROR:${replyKey(a)}`);

/** R1 + R2: one storage word of `address` at the pin (eth_getStorageAt, every provider, confirmed after the reply). */
async function pinnedStorageWord(quorum, address, slot) {
  const got = await pinnedRawReads(quorum, [["eth_getStorageAt", [address, hex32(slot), { blockHash: quorum.head.hash, requireCanonical: true }]]]);
  const { key } = agreedAnswer(got, 0, { keyOf: storageKey, quorumCode: "SCAN_QUORUM_UNMET", mismatchCode: "SCAN_STATE_MISMATCH", what: "the aggregator storage read" });
  if (!key.startsWith("WORD:")) throw refuse("SCAN_STATE_MISMATCH", "every confirmed provider answered the aggregator storage read with an error");
  return BigInt(`0x${key.slice(5)}`);
}

/**
 * R5 (batch): per item k, the batch with item k's step approving its repayment - 1, on every pinned provider (R1/R2);
 * each must revert StepFailed(liquidationSteps[k]) on every confirmed answer, else SIM_PULL_MISMATCH.
 */
async function measureBatchPulls(qx, { executor, operator, build, items }) {
  if (items.some((it) => it.flashAmount < 2n)) throw refuse("SIM_PULL_UNPROVABLE", "a 1-atom repayment cannot be under-approved");
  const probes = items.map((it, k) => build({ index: k, amount: it.flashAmount - 1n }));
  const tag = { blockHash: qx.head.hash, requireCanonical: true };
  const got = await pinnedRawReads(qx, probes.map((b) => ["eth_call", [{ from: operator, to: executor, data: b.encode(MAXU), gas: SIM_GAS }, tag]]));
  probes.forEach((b, k) => {
    const { key } = agreedAnswer(got, k, { keyOf: replyKey, quorumCode: "SIM_QUORUM_UNMET", mismatchCode: "SIM_PROVIDER_DISAGREEMENT", what: "a batch pull probe" });
    const u = key.startsWith("REVERT:0x") && key.length > 9 ? decodeV3Revert(key.slice(7)) : null;
    if (!(u?.name === "StepFailed" && u.args[0] === BigInt(b.liquidationSteps[k]))) {
      throw Object.assign(refuse("SIM_PULL_MISMATCH", "an under-approved batch item did not fail at its own liquidation step"), { detail: { revertSelector: revertSelectorOf(key.startsWith("REVERT:") ? key.slice(7) : null) } });
    }
  });
}

const withOverride = (p, ov) => ({ provider: p.provider, call: (m, params = []) => p.call(m, m === "eth_call" || m === "eth_estimateGas" ? [...params, ov] : params) });
/** R2: the quorum as the #832 / #833 readers see it here — every callMany strict (one provider's error answer refuses). */
const strictQuorum = (q) => ({ ...q, callMany: (items, o = {}) => q.callMany(items, { ...o, strictAnswers: true }) });

// ---- R4: THE status builder -------------------------------------------------------------------------------------------
const pick = (src, keys, ok) => Object.fromEntries(keys.filter((k) => src && Object.hasOwn(src, k) && ok(src[k])).map((k) => [k, src[k]]));
const isBig = (v) => typeof v === "bigint";
const isAddr = (v) => isStr(v, ADDRESS_RE);
const addrList = (v) => (Array.isArray(v) ? v.filter(isAddr) : []);
const BUCKETS = new Set(["ready", "refused", "dead"]);
const OPTION_BIGINTS = ["debtToCover", "flashAmount", "expectedNetBeforeBidWei", "profitWei", "simulatedProfitDebt", "gasUnits", "gasCostWei"];
const BORROWER_BIGINTS = ["healthFactorBefore", "healthFactorAfter", "debtToCover"];
const status = (s, fallback = "EVAL_ERROR") => (typeof s === "string" && OEV_STATUS_CODES.has(s) ? s : fallback);
/**
 * R4 STATUS — the ONE builder of every record the evaluator returns. Copies only closed-list codes, whitelisted bigint /
 * count fields, lower-case addresses and hashes, and calldata digests; anything else (text, raw calldata, a livePlan,
 * any unlisted field) is dropped. Never throws.
 */
export function oevStatusRecord(raw) {
  try {
    const r = raw && typeof raw === "object" ? raw : {};
    const out = { schema: OEV_EVAL_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, status: status(r.status) };
    if (r.trigger) {
      out.trigger = { ...pick(r.trigger, ["hintHash"], (v) => isStr(v, HASH_RE)), ...pick(r.trigger, ["aggregator"], isAddr), ...pick(r.trigger, ["feed"], (v) => isStr(v, /^[a-z0-9-]{1,40}$/)),
        ...pick(r.trigger, ["answer", "observationsTimestamp", "block", "maxBlock"], isBig) };
    }
    if (r.report) out.report = { ...pick(r.report, ["calldataKeccak"], (v) => isStr(v, HASH_RE)), ...pick(r.report, ["calldataBytes", "observationCount"], isSafeNat) };
    if (r.pin) out.pin = { ...pick(r.pin, ["number"], isBig), ...pick(r.pin, ["hash"], (v) => isStr(v, HASH_RE)) };
    if (r.onchain) out.onchain = pick(r.onchain, ["primaryRound", "primaryObservationsTimestamp", "aaveRound", "aaveAnswer", "aaveObservationsTimestamp"], isBig);
    if (r.affected) {
      out.affected = { ...pick(r.affected, ["scanned", "unreadable", "prefiltered", "prefilterTruncated", "modelled", "liquidatableNotModelled"], isSafeNat), ...pick(r.affected, ["round"], isBig),
        changedReserves: addrList(r.affected.changedReserves), buckets: pick(r.affected.buckets, ["ready", "refused", "dead"], isSafeNat) };
    }
    out.borrowers = (Array.isArray(r.borrowers) ? r.borrowers : []).filter((b) => isAddr(b?.borrower)).map((b) => ({
      borrower: b.borrower, bucket: BUCKETS.has(b.bucket) ? b.bucket : "refused", status: status(b.status),
      ...pick(b, BORROWER_BIGINTS, isBig), ...pick(b, ["debtAsset", "collateralAsset"], isAddr),
      ...(b.execution !== undefined ? { execution: status(b.execution) } : {}),
    }));
    out.batches = (Array.isArray(r.batches) ? r.batches : []).filter((b) => isAddr(b?.debtAsset)).map((b) => ({
      debtAsset: b.debtAsset, borrowers: addrList(b.borrowers), status: status(b.status, "BATCH_ERROR"), ...pick(b, ["expectedNetBeforeBidWei"], isBig),
    }));
    out.options = (Array.isArray(r.options) ? r.options : []).filter((o) => (o?.kind === "SINGLE" || o?.kind === "BATCH") && isAddr(o.debtAsset) && isStr(o.calldataKeccak, HASH_RE) && isSafeNat(o.calldataBytes)).map((o) => ({
      kind: o.kind, borrowers: addrList(o.borrowers), debtAsset: o.debtAsset, collateralAssets: addrList(o.collateralAssets), ...pick(o, OPTION_BIGINTS, isBig),
      calldataKeccak: o.calldataKeccak, calldataBytes: o.calldataBytes,
    }));
    out.timing = pick(r.timing, ["readMs", "overrideMs", "quoteSimMs", "batchMs", "totalMs"], (v) => typeof v === "number" && Number.isFinite(v));
    return out;
  } catch {
    return { schema: OEV_EVAL_SCHEMA, liveBroadcastCapable: LIVE_BROADCAST_CAPABLE, status: "EVAL_ERROR", borrowers: [], batches: [], options: [], timing: {} };
  }
}

/**
 * evaluate({ trigger, forwardData, quorum, deployment, borrowers }) -> the status record (never throws, R8). settings:
 * the keeper cascade settings #833's planner takes (minNetProfitWei > 0, R3); executors: chainId -> executor address.
 */
export function createOevOpportunityEvaluator({ executors = new Map(), settings, clock = () => performance.now() }) {
  const catalogs = new Map();
  const exec = createAaveV3ExecPlanner({ executors, settings, clock }); // R3: throws INVALID_INPUT unless minNetProfitWei > 0
  return async (input) => {
    const out = { status: "OK", trigger: null, report: null, pin: null, onchain: null, affected: null, borrowers: [], batches: [], options: [], timing: {} };
    const t0 = clock();
    try {
      await evaluateInto(out, input ?? {}, { executors, settings, exec, catalogs, clock, t0 });
    } catch (e) {
      out.status = codeOf(e); // R4: the code only; the message never leaves the process
    }
    try {
      out.timing.totalMs = clock() - t0;
    } catch { /* a clock that throws only loses the timing */ }
    return oevStatusRecord(out);
  };
}

async function evaluateInto(out, { trigger, forwardData, quorum, deployment, borrowers }, { executors, settings, exec, catalogs, clock, t0 }) {
  const t = validateSvrTrigger(trigger);
  out.trigger = { hintHash: t.hintHash, aggregator: t.aggregator, feed: t.feed.feed, answer: t.answer, observationsTimestamp: t.observationsTimestamp, block: t.block, maxBlock: t.maxBlock };
  const rep = decodeSvrReportFor(forwardData, t); // OEV: the exact report received, or nothing
  out.report = { calldataKeccak: rep.calldataKeccak, calldataBytes: rep.calldataBytes, observationCount: rep.observationCount };
  if (!Array.isArray(borrowers) || !borrowers.every(isAddr) || new Set(borrowers).size !== borrowers.length) throw refuse("INVALID_INPUT", "borrowers must be distinct lower-case addresses");
  const head = quorum?.head;
  if (typeof head?.number !== "bigint" || !isStr(head?.hash, HASH_RE) || typeof quorum.callMany !== "function") throw refuse("SCAN_QUORUM_UNMET", "no pinned scan quorum");
  out.pin = { number: head.number, hash: head.hash };
  if (head.number < t.stateBlock) throw refuse("PIN_STALE", `pin ${head.number} is before the hint's state block ${t.stateBlock}`);
  if (head.number >= t.maxBlock) throw refuse("TRIGGER_EXPIRED", `pin ${head.number} is at or past the bundle window's last block ${t.maxBlock}`);
  const [chainId, per, executor] = [t.chainId, AAVE_V3_PERIPHERY[t.chainId], executors.get(t.chainId) ?? null];
  const sq = strictQuorum(quorum); // R2
  // READ: one parallel round (callMany + storage word; the catalog's 2 rounds only on the first trigger)
  const shared = [[t.aggregator, FN.roundData], [t.feed.secondaryProxy, FN.roundData], [t.feed.secondaryProxy, FN.aggregator], [t.aggregator, FN.minAnswer], [t.aggregator, FN.maxAnswer],
    ...t.feed.direct.map((a) => [per.oracle, FN.source, [a]]), ...(executor ? [[executor, XFN.operator]] : [])].map(([target, fn, args]) => ({ target, fn, args }));
  const [rows, hotVars, catalog] = await Promise.all([
    sq.callMany([...shared, ...borrowers.map((b) => ({ target: deployment.pool, fn: GET_USER_ACCOUNT_DATA_FN, args: [b] }))], { mismatchCode: "SCAN_STATE_MISMATCH" }),
    pinnedStorageWord(quorum, t.aggregator, DUAL_AGGREGATOR_SLOTS.hotVars),
    catalogs.get(chainId) ?? loadAaveV3Catalog({ quorum: sq, chainId, deployment }).then((c) => (catalogs.set(chainId, c), c)),
  ]);
  const nWiring = 5 + t.feed.direct.length;
  const v = rows.slice(0, nWiring).map((r, i) => {
    if (!r.ok) throw refuse("ONCHAIN_READ_FAILED", `wiring read ${i} reverted or did not decode`);
    return r.value;
  });
  const [prim, aave, [spAggregator], [minAnswer], [maxAnswer]] = v;
  out.onchain = { primaryRound: prim[0], primaryObservationsTimestamp: prim[2], aaveRound: aave[0], aaveAnswer: aave[1], aaveObservationsTimestamp: aave[2] };
  if (prim[2] >= rep.observationsTimestamp || aave[2] >= rep.observationsTimestamp) {
    throw refuse("REPORT_ALREADY_ONCHAIN", `round ${prim[0]} (observed ${prim[2]}) / Aave view ${aave[0]} (observed ${aave[2]}) is at or past the report's ${rep.observationsTimestamp}`);
  }
  if (spAggregator !== t.aggregator || v.slice(5).some(([s]) => s !== t.feed.secondaryProxy)) throw refuse("FEED_MAPPING_CHANGED", "AaveOracle source or proxy aggregator differs from the pinned mapping");
  if (rep.answer < minAnswer || rep.answer > maxAnswer) throw refuse("ANSWER_OUT_OF_RANGE", `answer ${rep.answer} is outside [${minAnswer}, ${maxAnswer}]: transmitSecondary would revert`);
  if (aave[1] <= 0n) throw refuse("ORACLE_ANSWER_INVALID", `the Aave view answer ${aave[1]} is not positive`);
  const op = executor ? rows[nWiring] : null;
  const operator = op?.ok && op.value[0] !== ZERO ? op.value[0] : null; // R9: unreadable -> null -> EXECUTOR_OPERATOR_UNSET
  const pre = prefilterAffected({ rows: rows.slice(shared.length), borrowers, oldAnswer: aave[1], newAnswer: rep.answer });
  const { round, stateOverride } = dualAggregatorOverride({ aggregator: t.aggregator, hotVars, answer: rep.answer, observationsTimestamp: rep.observationsTimestamp, recordedTimestamp: head.timestampS });
  const t1 = clock();
  // OVERRIDE: the post-update reads and, concurrently, the prefiltered positions (no override: balances do not move)
  const R = catalog.reserves;
  const positions = async (list) => {
    try {
      return await readAaveV3SizingInputs({ quorum: sq, chainId, deployment, catalog, borrowers: list.map((a) => a.borrower) });
    } catch (e) {
      if (e?.code === "AAVE_CATALOG_CHANGED") catalogs.delete(chainId); // R9: never reuse a catalog the pin contradicts
      throw e;
    }
  };
  const first = pre.affected.slice(0, MAX_AFFECTED);
  const [sim, p1] = await Promise.all([
    sq.callMany([{ target: t.feed.secondaryProxy, fn: FN.roundData }, { target: per.oracle, fn: FN.prices, args: [R.map((r) => r.asset)] },
      ...pre.affected.map((a) => ({ target: deployment.pool, fn: GET_USER_ACCOUNT_DATA_FN, args: [a.borrower] }))], { mismatchCode: "SIM_PROVIDER_DISAGREEMENT", stateOverride }),
    positions(first),
  ]);
  const { market } = p1;
  if (!sim[0].ok || sim[0].value[1] !== rep.answer || sim[0].value[2] !== rep.observationsTimestamp) throw refuse("SIM_OVERRIDE_INEFFECTIVE", "the secondary proxy does not read the overridden round");
  if (!sim[1].ok || sim[1].value[0].length !== R.length) throw refuse("SIM_PRICES_UNREADABLE", "AaveOracle.getAssetsPrices under the override failed");
  const oldP = market.reserves.map((r) => r.price);
  const newP = sim[1].value[0];
  const [O, N] = [aave[1], rep.answer];
  const [lo, hi] = O < N ? [O, N] : [N, O];
  const changed = R.filter((r, i) => newP[i] !== oldP[i]).map((r) => r.asset);
  newP.forEach((p, i) => {
    if (p !== oldP[i] && (p * O * BPS > oldP[i] * hi * (BPS + 1n) || p * O * (BPS + 1n) < oldP[i] * lo * BPS)) throw refuse("PRICE_RATIO_OUT_OF_BOUND", `${R[i].asset} moved ${oldP[i]} -> ${p}, outside the feed's move`);
    if (t.feed.direct.includes(R[i].asset) && p !== N) throw refuse("SIM_MODEL_MISMATCH", `direct reserve ${R[i].asset} reads ${p}, not the new answer`);
  });
  // beyond the first MAX_AFFECTED: the overridden read decides (one more round for those it shows liquidatable)
  const rest = pre.affected.map((a, k) => ({ ...a, k })).slice(MAX_AFFECTED);
  const restUnreadable = rest.filter(({ k }) => !sim[2 + k].ok);
  const flips = rest.filter(({ k }) => sim[2 + k].ok && sim[2 + k].value[1] > 0n && sim[2 + k].value[5] < WAD);
  const restDead = rest.filter(({ k }) => sim[2 + k].ok && !(sim[2 + k].value[1] > 0n && sim[2 + k].value[5] < WAD));
  const late = flips.slice(0, MAX_AFFECTED);
  const users = [...p1.users, ...(late.length ? (await positions(late)).users : [])];
  const modelled = [...first.map((a, k) => ({ ...a, k })), ...late];
  out.affected = { scanned: borrowers.length, unreadable: pre.unreadable.length + restUnreadable.length, prefiltered: pre.affected.length, prefilterTruncated: pre.truncated.length,
    modelled: modelled.length, liquidatableNotModelled: flips.length - late.length, round, changedReserves: changed };
  // MODEL: exact HF before (== the pinned read) and after (== the overridden read); size the liquidatable ones
  const wi = R.findIndex((r) => r.asset === per.weth);
  const marketNew = { ...market, reserves: market.reserves.map((r, i) => ({ ...r, price: newP[i] })), wethPrice: newP[wi] };
  const cands = [];
  out.borrowers = modelled.map((a, i) => {
    const rec = { borrower: a.borrower, healthFactorBefore: a.row[5], healthFactorAfter: null };
    try {
      if (users[i].error) return { ...rec, bucket: "refused", status: "POSITION_UNREADABLE" };
      const b = accountDataV38({ market, user: users[i], prices: oldP });
      if (b.totalCollateralBase !== a.row[0] || b.totalDebtBase !== a.row[1] || b.healthFactor !== a.row[5]) throw refuse("MODEL_MISMATCH", "the v3.8 model at the pinned prices differs from getUserAccountData");
      const s = sim[2 + a.k];
      if (!s.ok) return { ...rec, bucket: "refused", status: "BORROWER_UNREADABLE" };
      const after = accountDataV38({ market, user: users[i], prices: newP });
      if (s.value[0] !== after.totalCollateralBase || s.value[1] !== after.totalDebtBase || s.value[5] !== after.healthFactor) throw refuse("SIM_MODEL_MISMATCH", "the v3.8 model at the new prices differs from the overridden getUserAccountData");
      rec.healthFactorAfter = after.healthFactor;
      if (!(after.totalDebtBase > 0n && after.healthFactor < WAD)) return { ...rec, bucket: "dead", status: "NOT_LIQUIDATABLE" };
      const sizing = planAaveV3Candidate({ market: marketNew, pair: selectAaveV3Pair({ market: marketNew, user: users[i], account: after }), account: after, gasPriceWei: head.baseFeePerGas, eMode: users[i].eMode });
      cands.push({ idx: i, borrower: a.borrower, totalDebtBase: after.totalDebtBase, healthFactor: after.healthFactor, sizing });
      return { ...rec, bucket: "refused", status: a.row[5] < WAD ? "LIQUIDATABLE" : "BECOMES_LIQUIDATABLE", debtAsset: sizing.debtAsset, collateralAsset: sizing.collateralAsset, debtToCover: sizing.plan?.debtToCover ?? null };
    } catch (e) {
      return { ...rec, bucket: "refused", status: codeOf(e) };
    }
  });
  // R7: the borrowers that were never modelled still land in exactly one bucket
  out.borrowers.push(
    ...pre.unreadable.map((borrower) => ({ borrower, bucket: "refused", status: "BORROWER_UNREADABLE" })),
    ...restUnreadable.map(({ borrower }) => ({ borrower, bucket: "refused", status: "BORROWER_UNREADABLE" })),
    ...pre.truncated.map((borrower) => ({ borrower, bucket: "refused", status: "PREFILTER_TRUNCATED" })),
    ...flips.slice(MAX_AFFECTED).map(({ borrower }) => ({ borrower, bucket: "refused", status: "MODEL_CAP_EXCEEDED" })),
  );
  const deadCount = pre.dead.length + restDead.length;
  const t2 = clock();
  // SIMULATE: #833's quote + executor simulation, every provider's eth_call / eth_estimateGas carrying the override
  const qx = { ...sq, scanProviders: quorum.scanProviders.map((p) => withOverride(p, stateOverride)) };
  const x = cands.length ? await exec({ quorum: qx, chainId, deployment, candidates: cands }) : { results: [] };
  const router = UNIV3_VENUES[chainId]?.router;
  const singles = [];
  x.results.forEach((r, k) => {
    const c = cands[k];
    out.borrowers[c.idx].execution = r.status; // (execStatusRecord's closed code; its livePlan is never copied, R6)
    // R3: offered only at net before bid >= the owner's minimum (> 0); the owner's per-tx cost cap still refuses
    if (typeof r.netProfitWei !== "bigint" || r.netProfitWei < settings.minNetProfitWei || r.status === "BASE_GAS_EXCEEDS_TX_COST_CAP" || typeof r.calldataKeccak !== "string") return;
    const z = c.sizing;
    const item = { borrower: c.borrower, collateralAsset: z.collateralAsset, debtToCover: z.plan.debtToCover, flashAmount: z.plan.borrowAmount, feeTier: r.quote?.feeTier ?? undefined };
    singles.push({ idx: c.idx, kind: "SINGLE", borrowers: [c.borrower], debtAsset: z.debtAsset, collateralAssets: [z.collateralAsset], debtToCover: item.debtToCover, flashAmount: item.flashAmount,
      expectedNetBeforeBidWei: r.netProfitWei, profitWei: r.profitWei, simulatedProfitDebt: r.simulatedProfit, gasUnits: r.gasUnits, gasCostWei: r.gasCostWei,
      calldataKeccak: r.calldataKeccak, calldataBytes: r.calldataBytes, item, debtUnitsPerEth: z.debtUnitsPerEth });
  });
  const t3 = clock();
  // BATCH: per debt asset, every offered single in one call (one more simulation round, all groups in parallel)
  const groups = new Map();
  for (const s of singles) (groups.get(s.debtAsset) ?? groups.set(s.debtAsset, []).get(s.debtAsset)).push(s);
  const kept = await Promise.all([...groups].filter(([, g]) => g.length > 1).map(async ([debtAsset, g]) => {
    const top = [...g].sort(byNet).slice(0, MAX_BATCH);
    const rec = { debtAsset, borrowers: top.map((s) => s.borrowers[0]) };
    try {
      const items = top.map((s) => s.item);
      const build = (approveAt = null) => buildAaveV3BatchCall({ executor, pool: deployment.pool, router, debtAsset, items, approveAt });
      const binding = build();
      const [r] = await Promise.all([simulate(qx, { executor, operator, binding }), measureBatchPulls(qx, { executor, operator, build, items })]); // R1 R2 R5
      const profitWei = debtUnitsToWei(r.actual, top[0].debtUnitsPerEth); // R3: rounded DOWN
      const econ = planEconomics({ profitWei, gasEstimate: r.gasEstimate, baseFeeWei: head.baseFeePerGas, settings }); // R3: gas units rounded UP
      const opt = { kind: "BATCH", borrowers: rec.borrowers, debtAsset, collateralAssets: items.map((it) => it.collateralAsset), debtToCover: items.reduce((a, it) => a + it.debtToCover, 0n),
        flashAmount: items.reduce((a, it) => a + it.flashAmount, 0n), expectedNetBeforeBidWei: econ.netProfitWei, profitWei, simulatedProfitDebt: r.actual, gasUnits: econ.gasUnits,
        gasCostWei: econ.gasCostWei, ...calldataDigest(binding.data) };
      const better = opt.expectedNetBeforeBidWei > top[0].expectedNetBeforeBidWei && opt.expectedNetBeforeBidWei >= settings.minNetProfitWei;
      out.batches.push({ ...rec, status: better ? "KEPT" : "NOT_BETTER_THAN_SINGLE", expectedNetBeforeBidWei: opt.expectedNetBeforeBidWei });
      return better ? opt : null;
    } catch (e) {
      out.batches.push({ ...rec, status: codeOf(e) === "EVAL_ERROR" ? "BATCH_ERROR" : codeOf(e) });
      return null;
    }
  }));
  out.options = [...singles.map(({ item, debtUnitsPerEth, idx, ...s }) => s), ...kept.filter(Boolean)].sort(byNet);
  // R7: ready = in an offered option; every other modelled borrower keeps its refused / dead bucket
  const ready = new Set(out.options.flatMap((o) => o.borrowers));
  for (const b of out.borrowers) if (ready.has(b.borrower)) b.bucket = "ready";
  const count = (k) => out.borrowers.filter((b) => b.bucket === k).length;
  out.affected.buckets = { ready: count("ready"), refused: count("refused"), dead: count("dead") + deadCount };
  if (out.borrowers.some((b) => OEV_UNREADABLE_CODES.has(b.status))) out.status = "DEGRADED";
  Object.assign(out.timing, { readMs: t1 - t0, overrideMs: t2 - t1, quoteSimMs: t3 - t2, batchMs: clock() - t3 });
}
