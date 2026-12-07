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
 *   - every eth_call is pinned by EIP-1898 { blockHash, requireCanonical: true }; eth_estimateGas names the block by
 *     number (the form every client takes) on a provider whose block at that number carries the evidence hash.
 * Fail closed, never a default: a revert, a provider disagreement, a head past the simulated block, a block that is
 * not the evidence block, a missing executor or route, or fewer than 2 providers each leave NO simulation record, only
 * `refusedReason` (+ `detail`). The record is stamped with block number, block hash and providers.
 */
import { quantityToBig, toQuantity } from "./rpc_safety.mjs";
import {
  MIN_ATTESTING_PROVIDERS, createLiveOracleLagEvidenceSource, decodeBlockHeader, guardExclusiveResult,
  readAttestedLatestHead, readAttestedOracleRounds,
} from "./oracle_lag_live_inputs.mjs";
import { MAX_UINT256, functionSelector, isProviderRpcError, isUnknownBlockRpcError, isValidAddress, revertDataOf } from "../keepers_evm/evm_live_signer.mjs";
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
// W69 #815 follow-up (N2): an error is "no answer" from that provider (it can neither veto nor attest; the >= 2 distinct
// attesting providers rule still has to be met by the others) ONLY when it is positively a provider fault: transport,
// unknown block, or isProviderRpcError (rate limit -32005, internal -32603 / -32002, timeout / busy / upstream wording;
// it is false for anything revert-shaped, incl. -32603 wrapping code 3 or revert data). Everything else fails closed and
// vetoes: revert data, code 3, revert wording, and any unrecognised execution error (e.g. Geth -32000 "invalid jump
// destination", "stack underflow", which carry no revert data).
// #816 round 3 (Codex review of 855ab739): isProviderRpcError looks only at the outer error and the first nesting levels,
// so a -32603 envelope with data "execution reverted", or code 3 under error.data.data, still read as a provider fault.
// A provider fault must carry NO revert evidence anywhere in the error: code 3, call-failure wording, or a hex data
// string (revert bytes, even a bare "0x") at any depth.
const CALL_EVIDENCE_WORDING_RE = /revert|invalid opcode|invalid jump|out of gas|gas required exceeds|insufficient (?:funds|balance)|nonce|stack (?:underflow|overflow|limit)|vm execution|execution error|write protection|call depth|return data out of bounds|max code size|contract creation|precompile|invalid code/i;
// #816 round 5: revert evidence anywhere in an error, by an ALLOW-list for faults rather than a list of bad shapes:
//  - any nested error-shaped object (it has a numeric code) must itself be a recognised provider fault or unknown-block
//    answer; an unrecognised nested error (e.g. -32000 "max code size exceeded" under data.originalError) is evidence
//  - structured revert markers (reverted: true, success: false, status 0) and code 3 are evidence
//  - call-failure wording in any string is evidence; hex counts as revert bytes only under revert-data keys
//  - request echoes (request / params / body / payload ...) are the caller's own calldata, never evidence
const REVERT_DATA_KEYS = new Set(["data", "returnData", "output", "result", "revert", "revertData", "error", "originalError", "cause"]);
const ECHO_KEYS = new Set(["request", "requests", "params", "body", "payload", "requestBody", "call", "tx", "transaction", "url", "headers", "stack"]);
const isFaultShape = (o) => isProviderRpcError(o) || isUnknownBlockRpcError(o);
function hasCallEvidence(v, depth = 0, seen = new Set(), key = "data") {
  if (depth > 32 || v === null || v === undefined) return false;
  if (typeof v === "string") return CALL_EVIDENCE_WORDING_RE.test(v) || (REVERT_DATA_KEYS.has(key) && /^0x(?:[0-9a-fA-F]{2})*$/.test(v));
  if (typeof v !== "object" || seen.has(v)) return false;
  seen.add(v);
  if (Number(v.code) === 3) return true;
  if (v.reverted === true || v.success === false || v.status === 0 || v.status === "0x0" || v.status === false) return true;
  if (typeof v.message === "string" && CALL_EVIDENCE_WORDING_RE.test(v.message)) return true;
  if (depth > 0 && v.code !== undefined && v.code !== null && Number.isFinite(Number(v.code)) && !isFaultShape(v)) return true;
  for (const k of Object.keys(v)) {
    if (k === "code" || ECHO_KEYS.has(k)) continue;
    if (hasCallEvidence(v[k], depth + 1, seen, k)) return true;
  }
  return false;
}
// #816 round 4: the unknown-block class gets the same deep revert-evidence scan as the provider-fault class
const isUnansweredError = (err) => Boolean(err?.transport === true || ((isUnknownBlockRpcError(err) || isProviderRpcError(err)) && !hasCallEvidence(err)));

/** Enforce strict XOR on a simulation result: `{ simulation }` OR `{ refusedReason }`, never both and never neither. */
export const guardSimulationResult = (res) => guardExclusiveResult(res, "simulation", "SIM_RESULT_INVALID");

function unwrapCallResult(val) {
  if (typeof val === "string") return HEX_BYTES_RE.test(val) ? { ok: true, hex: val.toLowerCase() } : { ok: false, reverted: false, detail: "non-hex return data" };
  if (val && typeof val === "object" && !Array.isArray(val)) {
    const raw = val.returnData ?? val.output ?? val.data;
    const hex = typeof raw === "string" && HEX_BYTES_RE.test(raw) ? raw.toLowerCase() : null;
    if (val.reverted === true || val.success === false || val.status === 0 || val.status === "0x0" || val.status === false) return { ok: false, reverted: true, data: hex };
    if (!(val.reverted === false || val.success === true || val.status === 1 || val.status === "0x1" || val.status === true)) return { ok: false, reverted: false, detail: "missing explicit non-reverted status" };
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
function checkExact(built, exact) {
  if (!exact.ok) return refuse("SIM_REVERTED", `plan:${built.v3.decodeRevert(revertDataOf(exact.error) ?? "0x")?.name ?? "UNDECODED"}`);
  const res = unwrapCallResult(exact.value);
  if (!res.ok) return res.reverted ? refuse("SIM_REVERTED", `plan:${(res.data && built.v3.decodeRevert(res.data)?.name) ?? "UNDECODED"}`) : refuse("SIM_RETURN_MALFORMED", `plan:${res.detail}`);
  return checkExactReturn(built, res.hex);
}

/** eth_estimateGas must answer a positive quantity: { gasUsed } or a refusal. */
function checkGas(built, gas) {
  if (!gas.ok) return refuse("SIM_REVERTED", `gas:${built.v3.decodeRevert(revertDataOf(gas.error) ?? "0x")?.name ?? "UNDECODED"}`);
  try {
    const gasUsed = quantityToBig(gas.value, "eth_estimateGas");
    if (gasUsed <= 0n) throw new Error("zero");
    return { gasUsed };
  } catch {
    return refuse("SIM_GAS_MALFORMED");
  }
}

/**
 * Simulate one built V3 plan ({ to, data, v3: binding }) at block { number, hash } on every probe ([{ provider,
 * call(method, params) }]). `fromHint`: the operator a previous attested simulation read; the simulation is then sent
 * in the same round as the header read and kept only if this round's own operator() read equals it. When
 * `attestedByProvider` is supplied (coalesced head attestation), skips redundant block/head RPCs. Returns
 * { simulation } or { refusedReason, detail? }. Never throws on provider faults.
 */
export async function simulatePlanAtBlock({ probes = [], built, block, fromHint = null, attestedByProvider = null, minProviders = MIN_ATTESTING_PROVIDERS, maxBlockLag = 0n, now = () => Date.now() } = {}) {
  const tag = { blockHash: block.hash, requireCanonical: true };
  const numTag = toQuantity(block.number);
  const excluded = [];
  const reads = await Promise.all(probes.map(async (p) => {
    const ask = (method, params) => settled(() => p.call(method, params));
    const out = (reason) => { excluded.push({ provider: p.provider, reason }); return null; }; // no witness, never a contradiction
    const sim = (from) => {
      const tx = { from, to: built.to, data: built.data, value: "0x0" };
      return Promise.all([ask("eth_call", [{ ...tx, data: built.v3.encode(MAX_UINT256) }, tag]), ask("eth_call", [tx, tag]), ask("eth_estimateGas", [tx, numTag])]);
    };
    const early = fromHint ? sim(fromHint) : null;
    const pre = attestedByProvider?.get(p.provider) ?? null;
    const [blk, head, op] = pre
      ? [{ ok: true, value: pre }, { ok: true, value: pre.headBlock }, await ask("eth_call", [{ to: built.to, data: SEL_OPERATOR }, tag])]
      : await Promise.all([ask("eth_getBlockByNumber", [numTag, false]), ask("eth_blockNumber", []), ask("eth_call", [{ to: built.to, data: SEL_OPERATOR }, tag])]);
    const veto = (reason, detail) => ({ provider: p.provider, ...refuse(reason, detail) });
    const isFault = (r) => !r.ok && isUnansweredError(r.error);
    // #816 round 3: an operator() call answer vetoes even when this provider's header reads failed
    if (!op.ok && !isFault(op)) return veto("SIM_EXECUTOR_UNREADABLE", "operator() reverted");
    // #816 round 4: a structured reverted result from operator() vetoes too, before any header fault can exclude this provider
    if (op.ok && unwrapCallResult(op.value).reverted) return veto("SIM_EXECUTOR_UNREADABLE", "operator() reverted");
    // #816 round 4: on the warm path the plan calls were already sent with the cached operator; a veto they returned must
    // not be dropped when this provider's header or operator() read faulted
    // (only when the early calls used THIS round's operator: if operator() answered a different address, the early
    // calls ran from a stale operator and their reverts say nothing about the plan)
    const opNow = (() => { if (!op.ok) return null; const r = unwrapCallResult(op.value); return r.ok && WORD_RE.test(r.hex) ? `0x${r.hex.slice(26)}` : null; })();
    const earlyVeto = async () => {
      if (!early || (op.ok && opNow !== fromHint)) return null;
      const [ep, ee, eg] = await early;
      const c = [isFault(ep) ? null : checkProbe(built, ep), isFault(ee) ? null : checkExact(built, ee), isFault(eg) ? null : checkGas(built, eg)];
      const v = c.find((x) => x?.refusedReason);
      return v ? { provider: p.provider, ...v } : null;
    };
    if (!blk.ok || !blk.value || !head.ok) return (await earlyVeto()) ?? out(!blk.ok || !blk.value ? "BLOCK_UNAVAILABLE" : "HEAD_UNREADABLE");
    if (!op.ok) return (await earlyVeto()) ?? out("OPERATOR_UNREADABLE");
    let header, headBlock, baseFee;
    try {
      header = pre ? pre.header : decodeBlockHeader(blk.value);
      headBlock = pre ? pre.headBlock : quantityToBig(head.value, "eth_blockNumber");
      baseFee = pre ? (typeof pre.baseFee === "bigint" ? pre.baseFee : quantityToBig(null, "baseFeePerGas")) : quantityToBig(blk.value.baseFeePerGas, "baseFeePerGas");
    } catch {
      return { provider: p.provider, ...refuse(header ? "SIM_HEAD_OR_BASE_FEE_MALFORMED" : "SIM_BLOCK_MISMATCH") };
    }
    // the provider's block at this number is not the block the oracle evidence was read at (a fork, or a reorg since)
    if (header.number !== block.number || header.hash !== block.hash) return { provider: p.provider, ...refuse("SIM_BLOCK_MISMATCH") };
    const opRes = unwrapCallResult(op.value);
    const from = opRes.ok && WORD_RE.test(opRes.hex) ? `0x${opRes.hex.slice(26)}` : null;
    if (!from || !/^0x0{24}/.test(opRes.hex) || !isValidAddress(from)) return { provider: p.provider, ...refuse("SIM_EXECUTOR_UNREADABLE", "operator() is not a non-zero address") };
    const [probe, exact, gas] = await (early && from === fromHint ? early : sim(from));
    // #816 round 3: judge EVERY call this provider answered first (structured results and error answers alike); a veto
    // from any of them wins. Only when none vetoes does a provider fault on some call make this provider unanswered.
    const probeCheck = isFault(probe) ? null : checkProbe(built, probe);
    const exactCheck = isFault(exact) ? null : checkExact(built, exact);
    const gasCheck = isFault(gas) ? null : checkGas(built, gas);
    for (const c of [probeCheck, exactCheck, gasCheck]) if (c?.refusedReason) return { provider: p.provider, ...c };
    for (const [r, what] of [[probe, "probe"], [exact, "plan"], [gas, "gas"]]) if (isFault(r)) return out(`${what.toUpperCase()}_UNANSWERED`);
    return { provider: p.provider, from, headBlock, baseFee, actual: probeCheck.actual, gasUsed: gasCheck.gasUsed };
  }));
  const answered = reads.filter(Boolean);
  const refused = answered.find((r) => r.refusedReason);
  if (refused) return guardSimulationResult(refuse(refused.refusedReason, `${refused.provider}${refused.detail ? ` ${refused.detail}` : ""}`));
  const providers = [...new Set(answered.map((r) => r.provider))].sort();
  if (providers.length < minProviders) return guardSimulationResult(refuse("SIM_UNATTESTED", excluded.map((e) => `${e.provider}:${e.reason}`).join(",")));
  const a = answered[0];
  if (!answered.every((r) => r.actual === a.actual && r.from === a.from && r.baseFee === a.baseFee)) return guardSimulationResult(refuse("SIM_PROVIDER_DISAGREE"));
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
            ? simulatePlanAtBlock({ probes: head.attestingProbes, built: j.built, block: head.block, fromHint: operators.get(j.built.to) ?? null, attestedByProvider: head.attestedByProvider, maxBlockLag, now }).catch((e) => refuse("SIM_FAILED", e?.code || e?.message))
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
        res = await simulatePlanAtBlock({ probes, built: built.plan, block: { number: at.blockNumber, hash: at.blockHash }, fromHint: operators.get(built.plan.to) ?? null, maxBlockLag, now });
        if (res.simulation) operators.set(built.plan.to, res.simulation.from);
      } catch (e) {
        res = refuse("SIM_FAILED", e?.code || e?.message);
      }
      return set(plan, res);
    }));
    return out;
  };
}
