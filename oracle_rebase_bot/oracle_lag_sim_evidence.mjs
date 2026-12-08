/**
 * W69 (Lane B): the LIVE supplier of the latency gate's simulation record (`plan.simulation`, pendle_pyth_latency_gate
 * verifyOracleRebaseRevmPreGate) for every ORACLE_LAG_PRESTAGE_PLAN that carries verified oracle evidence. Before this
 * module nothing supplied it, so every such plan stopped at the gate NO_SIMULATION_EVIDENCE.
 *
 * Read-only: zero keys, zero signing, zero sends (eth_getBlockByNumber, eth_blockNumber, eth_call, eth_estimateGas on
 * the rpc_safety read-only clients). The house pattern (keepers_evm evm_live_signer executeOne), on >= 2 DISTINCT
 * providers at the SAME block the oracle evidence was attested at (its provenance: number + hash):
 *   - the exact V3 plan live.execute() would build (same route lint, same binder), sent `from` the executor's own
 *     on-chain operator() (the only caller the executor accepts besides its owner; no key is needed to name it);
 *   - profit probe: eth_call of encode(type(uint256).max) must revert InsufficientProfit(actual, max) -> `actual` is
 *     the profit in profitToken raw units, exact BigInt;
 *   - the exact plan calldata (minProfit = the owner's floor) must return without reverting;
 *   - every eth_call AND eth_estimateGas is pinned by EIP-1898 { blockHash, requireCanonical: true } (#816 round 7: a
 *     number let a same-height reorg between the calls price gas on another block); a provider that does not accept
 *     the hash form simply does not attest.
 * Fail closed, never a default: a revert, a provider disagreement, a head past the simulated block, a block that is
 * not the evidence block, a missing executor or route, or fewer than 2 providers each leave NO simulation record, only
 * `refusedReason` (+ `detail`). The record is stamped with block number, block hash and providers.
 */
import { FN_MC_GET_BLOCK_NUMBER, FN_MC_GET_BLOCK_TIMESTAMP, MULTICALL3_ADDRESS, quantityToBig, toQuantity } from "./rpc_safety.mjs";
import { MULTICALL3_ATTESTATION_EXCEPTIONS } from "../keepers_evm/evm_rpc.mjs";
import {
  MIN_ATTESTING_PROVIDERS, createLiveOracleLagEvidenceSource, decodeBlockHeader, guardExclusiveResult,
  readAttestedLatestHead, readAttestedOracleRounds,
} from "./oracle_lag_live_inputs.mjs";
import { MAX_UINT256, functionSelector, isValidAddress, revertDataOf } from "../keepers_evm/evm_live_signer.mjs";
import { abiDecode } from "../keepers_evm/executor_v3_encoder.mjs";

export const SIM_EVIDENCE_SCHEMA = "apex.oracle_rebase_bot.oracle_lag_sim_evidence.v1";
const SEL_OPERATOR = functionSelector("operator()");
const SEL_INSUFFICIENT_PROFIT = functionSelector("InsufficientProfit(uint256,uint256)");
const HASH_RE = /^0x[0-9a-f]{64}$/;
const WORD_RE = /^0x[0-9a-fA-F]{64}$/;
const HEX_BYTES_RE = /^0x(?:[0-9a-fA-F]{2})*$/;

const settled = (fn) => Promise.resolve().then(fn).then((value) => ({ ok: true, value }), (error) => ({ ok: false, error }));
const refuse = (refusedReason, detail = null) => ({ refusedReason, ...(detail ? { detail: String(detail).slice(0, 96) } : {}) });
const maxBig = (xs) => xs.reduce((a, b) => (b > a ? b : a));
// #816 round 6 (redesign): no error classification. A provider ATTESTS only with a fully well-formed successful answer to
// every call (operator(), the InsufficientProfit probe, the exact plan call, eth_estimateGas) at the pinned block hash.
// Anything else from a provider, whatever its shape (an error, a revert, a timeout, a malformed or contradictory
// result), means that provider does not attest: it can neither veto nor pass a plan. Safety comes from requiring >= 2
// distinct attesting providers that AGREE (same profit, operator and base fee): two EVMs executing the same call at the
// same pinned block hash are deterministic, so one provider answering differently is faulty or off-chain and is
// outvoted only when two others agree, and a disagreement between attesting providers refuses. The executor's
// on-chain minProfit check still bounds any loss to gas. Five rounds of classifying RPC error shapes kept finding new
// shapes in both directions; this removes the classifier instead of extending it.

/** Enforce strict XOR on a simulation result: `{ simulation }` OR `{ refusedReason }`, never both and never neither. */
export const guardSimulationResult = (res) => guardExclusiveResult(res, "simulation", "SIM_RESULT_INVALID");

function unwrapCallResult(val) {
  if (typeof val === "string") return HEX_BYTES_RE.test(val) ? { ok: true, hex: val.toLowerCase() } : { ok: false, reverted: false, detail: "non-hex return data" };
  if (val && typeof val === "object" && !Array.isArray(val)) {
    if (val.error !== undefined) return { ok: false, reverted: false, detail: "result object also carries an error" };
    // #816 round 7: one payload and one consistent outcome, or the answer is malformed (never read the convenient half)
    const payloads = ["returnData", "output", "data"].filter((k) => val[k] !== undefined).map((k) => val[k]);
    if (payloads.length > 1 && !payloads.every((x) => typeof x === "string" && x.toLowerCase() === String(payloads[0]).toLowerCase())) {
      return { ok: false, reverted: false, detail: "conflicting return payloads" };
    }
    const raw = payloads[0];
    const hex = typeof raw === "string" && HEX_BYTES_RE.test(raw) ? raw.toLowerCase() : null;
    const failedFlag = val.reverted === true || val.success === false || val.status === 0 || val.status === "0x0" || val.status === false;
    const okFlag = val.reverted === false || val.success === true || val.status === 1 || val.status === "0x1" || val.status === true;
    if (failedFlag && okFlag) return { ok: false, reverted: false, detail: "conflicting status flags" };
    if (failedFlag) return { ok: false, reverted: true, data: hex };
    if (!okFlag) return { ok: false, reverted: false, detail: "missing explicit non-reverted status" };
    return hex !== null ? { ok: true, hex } : { ok: false, reverted: false, detail: "malformed returnData" };
  }
  return { ok: false, reverted: false, detail: "empty or non-string return data" };
}

function checkExactReturn(built, hex) {
  const [decodeReturn, returnTypes] = [built.decodeReturn ?? built.v3?.decodeReturn ?? null, built.returnTypes ?? built.v3?.returnTypes ?? null];
  if (typeof decodeReturn === "function" || (Array.isArray(returnTypes) && returnTypes.length > 0)) {
    if (hex === "0x") return refuse("SIM_RETURN_EMPTY", "plan:empty return data");
    if ((hex.length - 2) % 64 !== 0 || (Array.isArray(returnTypes) && hex.length < 2 + returnTypes.length * 64)) return refuse("SIM_RETURN_PARTIAL", "plan:partial return data");
    try {
      const decoded = typeof decodeReturn === "function" ? decodeReturn(hex) : abiDecode(returnTypes, hex);
      if (decoded === null || decoded === undefined || decoded === false) return refuse("SIM_RETURN_UNDECODABLE", "plan:undecodable return data");
    } catch (err) {
      return refuse(/too short|out of bounds|overrun/i.test(String(err?.message ?? "")) ? "SIM_RETURN_PARTIAL" : "SIM_RETURN_UNDECODABLE", "plan:return decode failed");
    }
  } else if (hex !== "0x") {
    const rev = built.v3?.decodeRevert?.(hex);
    return rev ? refuse("SIM_REVERTED", `plan:${rev.name}`) : refuse("SIM_RETURN_MALFORMED", "plan:unexpected bytes on void V3 call");
  }
  const why = typeof built.checkReturn === "function" ? built.checkReturn(hex) : null;
  return why ? refuse("SIM_RETURN_MALFORMED", `plan:${why}`) : null;
}

/** The minProfit = MAX probe must revert exactly InsufficientProfit(actual, MAX): { actual } or a refusal. */
function checkProbe(built, probe) {
  let hex;
  if (probe.ok) {
    const pu = unwrapCallResult(probe.value);
    if (pu.ok) return refuse("SIM_PROBE_DID_NOT_REVERT");
    if (!pu.reverted) return refuse("SIM_RETURN_MALFORMED", `probe:${pu.detail}`);
    hex = pu.data;
  } else {
    if (!isRevertAnswer(probe.error)) return refuse("PROBE_UNANSWERED");
    hex = revertDataOf(probe.error);
  }
  if (!hex || hex === "0x") return refuse("SIM_REVERTED", "probe:UNDECODED");
  if (hex.slice(0, 10) === SEL_INSUFFICIENT_PROFIT && hex.length !== 10 + 128) return refuse("SIM_RETURN_MALFORMED", "probe:partial or trailing InsufficientProfit bytes");
  const dec = built.v3.decodeRevert(hex);
  if (dec?.name !== "InsufficientProfit") return refuse("SIM_REVERTED", `probe:${dec?.name ?? "UNDECODED"}`);
  if (!Array.isArray(dec.args) || dec.args.length !== 2 || typeof dec.args[0] !== "bigint" || dec.args[0] < 0n || dec.args[1] !== MAX_UINT256) {
    return refuse("SIM_RETURN_MALFORMED", "probe:bad InsufficientProfit args");
  }
  return { actual: dec.args[0] };
}

/** The exact plan call must succeed with well-formed return data: null (ok) or a refusal. */
// label only: an error answer with revert evidence is a revert, anything else is no answer (neither attests)
const codeOf = (e) => { try { return Number(e?.code); } catch { return NaN; } };
const isRevertAnswer = (err) => { try { return codeOf(err) === 3 || revertDataOf(err) !== null; } catch { return false; } };
function checkExact(built, exact) {
  if (!exact.ok) return isRevertAnswer(exact.error) ? refuse("SIM_REVERTED", `plan:${built.v3.decodeRevert(revertDataOf(exact.error) ?? "0x")?.name ?? "UNDECODED"}`) : refuse("PLAN_UNANSWERED");
  const res = unwrapCallResult(exact.value);
  if (!res.ok) return res.reverted ? refuse("SIM_REVERTED", `plan:${(res.data && built.v3.decodeRevert(res.data)?.name) ?? "UNDECODED"}`) : refuse("SIM_RETURN_MALFORMED", `plan:${res.detail}`);
  return checkExactReturn(built, res.hex);
}

/** eth_estimateGas must answer a positive quantity: { gasUsed } or a refusal. */
function checkGas(built, gas) {
  if (!gas.ok) return isRevertAnswer(gas.error) ? refuse("SIM_REVERTED", `gas:${built.v3.decodeRevert(revertDataOf(gas.error) ?? "0x")?.name ?? "UNDECODED"}`) : refuse("GAS_UNANSWERED");
  try {
    const gasUsed = quantityToBig(gas.value, "eth_estimateGas");
    // #816 round 7: below the 21,000 intrinsic gas of any transaction is not an estimate (it must not supply a vote)
    if (gasUsed < 21_000n || gasUsed > 60_000_000n) throw new Error("implausible");
    return { gasUsed };
  } catch {
    return refuse("SIM_GAS_MALFORMED");
  }
}

/** Attesting providers' eth_estimateGas answers must agree within this many bps of the lowest (#816 round 9). */
export const GAS_ESTIMATE_TOLERANCE_BPS = 200n;

/**
 * Simulate one built V3 plan ({ to, data, v3: binding }) at block { number, hash } on every probe ([{ provider,
 * call(method, params) }]). `fromHint`: the operator a previous attested simulation read; the simulation is then sent
 * in the same round as the header read and kept only if this round's own operator() read equals it. When
 * `attestedByProvider` is supplied (coalesced head attestation), skips redundant block/head RPCs. Returns
 * { simulation } or { refusedReason, detail? }. Never throws on provider faults.
 */
export async function simulatePlanAtBlock({ probes = [], built, block, fromHint = null, attestedByProvider = null, minProviders = MIN_ATTESTING_PROVIDERS, maxBlockLag = 0n, now = () => Date.now(), chainId = null } = {}) {
  const tag = { blockHash: block.hash, requireCanonical: true };
  const numTag = toQuantity(block.number);
  const excluded = [];
  const revertedPlan = [];
  const reads = await Promise.all(probes.map(async (p) => {
    const out = (reason) => { excluded.push({ provider: p.provider, reason }); return null; }; // no witness, never a contradiction
    // #816 round 7: any exception while judging ONE provider's answers (a malformed error object, a throwing getter)
    // only excludes that provider; it never fails the whole simulation for the others
    try { return await judgeProvider(p, out); } catch { return out("MALFORMED_ANSWER"); }
  }));
  async function judgeProvider(p, out) {
    const ask = (method, params) => settled(() => p.call(method, params));
    // #816 round 8 (Codex @ c4c19602: a public RPC answered eth_estimateGas for a hash it does not have): a provider
    // attests only if it PROVES it executes at the pinned block. A pinned eth_call to Multicall3 in the same wave must
    // return the pinned block's number (its timestamp on chains whose Multicall3 reports the parent chain's number);
    // a provider that silently ignores the pin answers its own head instead and does not attest. The gas estimate is
    // then combined by the maximum of attesting providers only: an unpinned estimate can only overstate cost.
    const pinByTimestamp = chainId !== null && MULTICALL3_ATTESTATION_EXCEPTIONS.has(BigInt(chainId));
    const pinCheckCall = () => ask("eth_call", [{ to: MULTICALL3_ADDRESS, data: (pinByTimestamp ? FN_MC_GET_BLOCK_TIMESTAMP : FN_MC_GET_BLOCK_NUMBER).selector }, tag]);
    const sim = (from) => {
      const tx = { from, to: built.to, data: built.data, value: "0x0" };
      return Promise.all([ask("eth_call", [{ ...tx, data: built.v3.encode(MAX_UINT256) }, tag]), ask("eth_call", [tx, tag]), ask("eth_estimateGas", [tx, tag]), pinCheckCall()]);
    };
    const early = fromHint ? sim(fromHint) : null;
    const pre = attestedByProvider?.get(p.provider) ?? null;
    const [blk, head, op] = pre
      ? [{ ok: true, value: pre }, { ok: true, value: pre.headBlock }, await ask("eth_call", [{ to: built.to, data: SEL_OPERATOR }, tag])]
      : await Promise.all([ask("eth_getBlockByNumber", [numTag, false]), ask("eth_blockNumber", []), ask("eth_call", [{ to: built.to, data: SEL_OPERATOR }, tag])]);
    // Every early return below is "this provider does not attest" (with the reason kept for the refusal detail); a
    // well-formed revert of the PLAN itself is remembered only to label a refusal SIM_REVERTED when too few attest.
    if (!blk.ok || !blk.value || !head.ok) return out(!blk.ok || !blk.value ? "BLOCK_UNAVAILABLE" : "HEAD_UNREADABLE");
    // (label only: a revert says the address is not an executor; anything else is just no answer)
    if (!op.ok) return out(isRevertAnswer(op.error) ? "SIM_EXECUTOR_UNREADABLE operator() reverted" : "OPERATOR_UNREADABLE");
    let header, headBlock, baseFee;
    try {
      header = pre ? pre.header : decodeBlockHeader(blk.value);
      headBlock = pre ? pre.headBlock : quantityToBig(head.value, "eth_blockNumber");
      baseFee = pre ? (typeof pre.baseFee === "bigint" ? pre.baseFee : quantityToBig(null, "baseFeePerGas")) : quantityToBig(blk.value.baseFeePerGas, "baseFeePerGas");
    } catch {
      return out(header ? "SIM_HEAD_OR_BASE_FEE_MALFORMED" : "SIM_BLOCK_MISMATCH");
    }
    // the provider's block at this number is not the block the evidence was read at (a fork, or a reorg since)
    if (header.number !== block.number || header.hash !== block.hash) return out("SIM_BLOCK_MISMATCH");
    // a provider that served block N but reports a head below N contradicts itself: it does not attest
    if (headBlock < block.number) return out("HEAD_BELOW_BLOCK");
    const opRes = unwrapCallResult(op.value);
    const from = opRes.ok && WORD_RE.test(opRes.hex) ? `0x${opRes.hex.slice(26)}` : null;
    if (!from || !/^0x0{24}/.test(opRes.hex) || !isValidAddress(from)) return out("SIM_EXECUTOR_UNREADABLE operator() is not a non-zero address");
    // warm path: the early calls count only when they were sent from the operator this round reads
    const [probe, exact, gas, pinned] = await (early && from === fromHint ? early : sim(from));
    const pinRes = pinned.ok ? unwrapCallResult(pinned.value) : null;
    const pinWord = pinRes?.ok && WORD_RE.test(pinRes.hex) ? BigInt(pinRes.hex) : null;
    if (pinWord === null || pinWord !== (pinByTimestamp ? header.timestampS : block.number)) return out("PIN_NOT_HONOURED");
    const probeCheck = checkProbe(built, probe);
    const exactCheck = checkExact(built, exact);
    const gasCheck = checkGas(built, gas);
    const failed = [probeCheck, exactCheck, gasCheck].find((c) => c?.refusedReason);
    if (failed) {
      const planReverted = failed.refusedReason === "SIM_REVERTED" && /:(?!UNDECODED)/.test(String(failed.detail ?? ""));
      if (planReverted) revertedPlan.push({ provider: p.provider, detail: failed.detail });
      return out(`${failed.refusedReason}${failed.detail ? ` ${failed.detail}` : ""}`);
    }
    return { provider: p.provider, from, headBlock, baseFee, actual: probeCheck.actual, gasUsed: gasCheck.gasUsed };
  }
  const answered = reads.filter(Boolean);
  const providers = [...new Set(answered.map((r) => r.provider))].sort();
  if (providers.length < minProviders) {
    // too few attest: label it SIM_REVERTED when a provider decoded a revert of the plan itself, else SIM_UNATTESTED
    if (revertedPlan.length) return guardSimulationResult(refuse("SIM_REVERTED", `${revertedPlan[0].provider} ${revertedPlan[0].detail}`));
    // every excluded provider failed the same named way (e.g. all report the probe did not revert): keep that code
    const codes = new Set(excluded.map((e) => String(e.reason).split(" ")[0]));
    const only = codes.size === 1 ? [...codes][0] : null;
    const detail = excluded.map((e) => `${e.provider}:${e.reason}`).join(",");
    return guardSimulationResult(refuse(only && only.startsWith("SIM_") ? only : "SIM_UNATTESTED", detail));
  }
  const a = answered[0];
  if (!answered.every((r) => r.actual === a.actual && r.from === a.from && r.baseFee === a.baseFee)) return guardSimulationResult(refuse("SIM_PROVIDER_DISAGREE"));
  // #816 round 9 (Codex @ c41bfbf0): no standard JSON-RPC answer proves WHICH block eth_estimateGas ran at (the
  // Multicall3 pin check proves it for eth_call only), so the estimates are bound by AGREEMENT instead: every attesting
  // provider's estimate must sit within GAS_ESTIMATE_TOLERANCE_BPS of the lowest, else the plan is refused. 2 % admits
  // geth's own estimate search ratio (1.5 %, estimateGasErrorRatio) between honest clients, the same bound the keepers
  // signer quorum uses (#827). Inside it, the highest estimate is recorded.
  const gasLow = answered.reduce((m, r) => (r.gasUsed < m ? r.gasUsed : m), a.gasUsed);
  const gasHigh = maxBig(answered.map((r) => r.gasUsed));
  if ((gasHigh - gasLow) * 10_000n > gasLow * GAS_ESTIMATE_TOLERANCE_BPS) {
    return guardSimulationResult(refuse("SIM_PROVIDER_DISAGREE", `gas estimates ${gasLow} and ${gasHigh} are more than ${GAS_ESTIMATE_TOLERANCE_BPS} bps apart`));
  }
  // staleness uses the HIGHEST head any attesting provider reports (maxBlockLag 0 is never relaxed): one honest provider
  // already on a newer block must refuse a stale simulation. The trade-off, accepted on purpose: one attesting provider
  // can force this refusal by inflating its head (a liveness cost only: it can never make a plan pass).
  const headBlock = maxBig([block.number, ...answered.map((r) => r.headBlock)]);
  if (headBlock - block.number > maxBlockLag) return guardSimulationResult(refuse("SIM_BLOCK_STALE", `head ${headBlock} > simulated ${block.number}`));
  const grossProfitWei = typeof built.v3.profitToWei === "function" ? built.v3.profitToWei(a.actual) : null;
  if (typeof grossProfitWei !== "bigint") return guardSimulationResult(refuse("SIM_PROFIT_WEI_UNKNOWN", "cannot convert the probed profit to native wei"));
  return guardSimulationResult({
    simulation: {
      schema: SIM_EVIDENCE_SCHEMA, simEngine: "local_eth_call", simReverted: false,
      // gas: the highest estimate any provider gave; price: the block's base fee carried one block up (EIP-1559 +12.5%)
      gasUsed: maxBig(answered.map((r) => r.gasUsed)), gasPriceWei: (a.baseFee * 1_125n + 999n) / 1_000n, baseFeePerGasWei: a.baseFee,
      grossProfitWei, profitRaw: a.actual, profitToken: built.v3.profitToken ?? null, minProfitFloorRaw: built.v3.floor,
      blockNumber: block.number, blockHash: block.hash, headBlock, simTsMs: Math.floor(now()), providers, from: a.from, to: built.to,
    },
  });
}

/** Coalesced fast-chain oracle-lag supplier: attests latest >=2-provider head, then runs oracle read + V3 simulation pinned to that blockHash in parallel. */
export function createCoalescedOracleLagSource({ cfg, probes = [], buildPlan, refStream = () => null, now = () => Date.now(), bounds = {}, maxBlockLag = 0n, readFeeds } = {}) {
  const operators = new Map();
  const evidenceSrc = createLiveOracleLagEvidenceSource({ cfg, probes, refStream, now, bounds, ...(readFeeds ? { readFeeds } : {}) });
  return async function coalescedOracleLag({ scans = [] } = {}) {
    const simulations = new Map();
    const evidence = await evidenceSrc({
      scans,
      onWanted: async ({ wanted, scan, scanBlock }) => {
        const jobs = wanted.map((w) => {
          try {
            const built = buildPlan({ scanner: scan.scanner, chainId: scan.chainId, plan: w.plan });
            return built?.plan ? { w, built: built.plan } : { w, built: null, refused: refuse(built?.reason || "SIM_ROUTE_REFUSED", built?.detail) };
          } catch (e) { return { w, built: null, refused: refuse("SIM_FAILED", e?.code || e?.message) }; }
        });
        const head = await readAttestedLatestHead({ probes, chainId: cfg.chainId, minBlockNumber: scanBlock });
        if (!head.ok) return head;
        const [oracleRead, ...simResults] = await Promise.all([
          readAttestedOracleRounds({ chainId: cfg.chainId, blockNumber: head.block.number, feeds: wanted, attestedHead: head }),
          ...jobs.map((j) => (j.built
            ? simulatePlanAtBlock({ probes: head.attestingProbes, built: j.built, block: head.block, fromHint: operators.get(j.built.to) ?? null, attestedByProvider: head.attestedByProvider, maxBlockLag, now, chainId: cfg.chainId }).catch((e) => refuse("SIM_FAILED", e?.code || e?.message))
            : Promise.resolve(j.refused))),
        ]);
        jobs.forEach((j, idx) => {
          const res = guardSimulationResult(simResults[idx]);
          if (j.built && res.simulation) operators.set(j.built.to, res.simulation.from);
          simulations.set(j.w.plan, res);
        });
        return oracleRead;
      },
    });
    return { evidence, simulations };
  };
}

/**
 * The simulation source runCycle calls as `simulationEvidence({ scans, evidence })` after the oracle evidence is
 * attached: Map(plan object -> { simulation } | { refusedReason, detail? }) for every ORACLE_LAG_PRESTAGE_PLAN that
 * carries verified `oracleEvidence`. No I/O when there is none. `buildPlan({ scanner, chainId, plan })` returns
 * { plan: { to, data, v3 } } (the exact V3 plan) or { reason, detail? }.
 */
export function createLiveOracleLagSimulationSource({ probes = [], buildPlan, now = () => Date.now(), maxBlockLag = 0n } = {}) {
  const operators = new Map(); // executor -> the operator the last attested simulation read (a hint, re-read every cycle)
  return async function liveOracleLagSimulation({ scans = [], evidence = null } = {}) {
    const out = new Map();
    const set = (plan, r) => out.set(plan, guardSimulationResult(r));
    const scan = (Array.isArray(scans) ? scans : []).find((s) => s?.scanner === "oracle_lag");
    const plans = (Array.isArray(scan?.plans) ? scan.plans : []).filter((p) => p?.kind === "ORACLE_LAG_PRESTAGE_PLAN" && typeof p.opportunityId === "string" && p.oracleEvidence);
    await Promise.all(plans.map(async (plan) => {
      const by = evidence?.byOpportunity;
      const at = by && Object.hasOwn(by, plan.opportunityId) ? by[plan.opportunityId]?.provenance?.chainlink : null;
      if (typeof at?.blockNumber !== "bigint" || at.blockNumber <= 0n || !HASH_RE.test(String(at.blockHash))) return set(plan, refuse("SIM_EVIDENCE_BLOCK_UNKNOWN"));
      if (at.chainId !== scan.chainId || typeof scan.summary?.blockNumber !== "bigint" || at.blockNumber < scan.summary.blockNumber) {
        return set(plan, refuse("SIM_BLOCK_MISMATCH", "evidence block is not the scan block"));
      }
      let res;
      try {
        const built = buildPlan({ scanner: scan.scanner, chainId: scan.chainId, plan });
        if (!built?.plan) return set(plan, refuse(built?.reason || "SIM_ROUTE_REFUSED", built?.detail));
        res = await simulatePlanAtBlock({ probes, built: built.plan, block: { number: at.blockNumber, hash: at.blockHash }, fromHint: operators.get(built.plan.to) ?? null, maxBlockLag, now, chainId: scan.chainId });
        if (res.simulation) operators.set(built.plan.to, res.simulation.from);
      } catch (e) {
        res = refuse("SIM_FAILED", e?.code || e?.message);
      }
      return set(plan, res);
    }));
    return out;
  };
}
