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
import { MIN_ATTESTING_PROVIDERS, decodeBlockHeader } from "./oracle_lag_live_inputs.mjs";
import { MAX_UINT256, functionSelector, isValidAddress, revertDataOf } from "../keepers_evm/evm_live_signer.mjs";

export const SIM_EVIDENCE_SCHEMA = "apex.oracle_rebase_bot.oracle_lag_sim_evidence.v1";
const SEL_OPERATOR = functionSelector("operator()");
const HASH_RE = /^0x[0-9a-f]{64}$/;
const WORD_RE = /^0x[0-9a-fA-F]{64}$/;

const settled = (fn) => Promise.resolve().then(fn).then((value) => ({ ok: true, value }), (error) => ({ ok: false, error }));
const refuse = (refusedReason, detail = null) => ({ refusedReason, ...(detail ? { detail: String(detail).slice(0, 96) } : {}) });
const maxBig = (xs) => xs.reduce((a, b) => (b > a ? b : a));

/**
 * Simulate one built V3 plan ({ to, data, v3: binding }) at block { number, hash } on every probe ([{ provider,
 * call(method, params) }]). `fromHint`: the operator a previous attested simulation read; the simulation is then sent
 * in the same round as the header read and kept only if this round's own operator() read equals it. Returns
 * { simulation } or { refusedReason, detail? }. Never throws on provider faults.
 */
export async function simulatePlanAtBlock({ probes = [], built, block, fromHint = null, minProviders = MIN_ATTESTING_PROVIDERS, maxBlockLag = 0n, now = () => Date.now() } = {}) {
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
    const [blk, head, op] = await Promise.all([ask("eth_getBlockByNumber", [numTag, false]), ask("eth_blockNumber", []), ask("eth_call", [{ to: built.to, data: SEL_OPERATOR }, tag])]);
    if (!blk.ok || !blk.value || !head.ok) return out(!blk.ok || !blk.value ? "BLOCK_UNAVAILABLE" : "HEAD_UNREADABLE");
    if (!op.ok) return revertDataOf(op.error) === null ? out("OPERATOR_UNREADABLE") : { provider: p.provider, ...refuse("SIM_EXECUTOR_UNREADABLE", "operator() reverted") };
    let header, headBlock, baseFee;
    try {
      header = decodeBlockHeader(blk.value);
      headBlock = quantityToBig(head.value, "eth_blockNumber");
      baseFee = quantityToBig(blk.value.baseFeePerGas, "baseFeePerGas");
    } catch {
      return { provider: p.provider, ...refuse(header ? "SIM_HEAD_OR_BASE_FEE_MALFORMED" : "SIM_BLOCK_MISMATCH") };
    }
    // the provider's block at this number is not the block the oracle evidence was read at (a fork, or a reorg since)
    if (header.number !== block.number || header.hash !== block.hash) return { provider: p.provider, ...refuse("SIM_BLOCK_MISMATCH") };
    const from = WORD_RE.test(String(op.value)) ? `0x${op.value.slice(26).toLowerCase()}` : null;
    if (!from || !/^0x0{24}/.test(op.value) || !isValidAddress(from)) return { provider: p.provider, ...refuse("SIM_EXECUTOR_UNREADABLE", "operator() is not a non-zero address") };
    const [probe, exact, gas] = await (early && from === fromHint ? early : sim(from));
    // an error answer that carries no revert payload (unknown block, transport) is no witness; a revert is final
    for (const [r, what] of [[probe, "probe"], [exact, "plan"], [gas, "gas"]]) {
      if (!r.ok && revertDataOf(r.error) === null) return out(`${what.toUpperCase()}_UNANSWERED`);
    }
    if (probe.ok) return { provider: p.provider, ...refuse("SIM_PROBE_DID_NOT_REVERT") };
    const dec = built.v3.decodeRevert(revertDataOf(probe.error));
    if (dec?.name !== "InsufficientProfit") return { provider: p.provider, ...refuse("SIM_REVERTED", `probe:${dec?.name ?? "UNDECODED"}`) };
    for (const [r, what] of [[exact, "plan"], [gas, "gas"]]) {
      if (!r.ok) return { provider: p.provider, ...refuse("SIM_REVERTED", `${what}:${built.v3.decodeRevert(revertDataOf(r.error))?.name ?? "UNDECODED"}`) };
    }
    let gasUsed;
    try {
      gasUsed = quantityToBig(gas.value, "eth_estimateGas");
      if (gasUsed <= 0n) throw new Error("zero");
    } catch {
      return { provider: p.provider, ...refuse("SIM_GAS_MALFORMED") };
    }
    return { provider: p.provider, from, headBlock, baseFee, actual: BigInt(dec.args[0]), gasUsed };
  }));
  const answered = reads.filter(Boolean);
  const refused = answered.find((r) => r.refusedReason);
  if (refused) return refuse(refused.refusedReason, `${refused.provider}${refused.detail ? ` ${refused.detail}` : ""}`);
  const providers = [...new Set(answered.map((r) => r.provider))].sort();
  if (providers.length < minProviders) return refuse("SIM_UNATTESTED", excluded.map((e) => `${e.provider}:${e.reason}`).join(","));
  const a = answered[0];
  if (!answered.every((r) => r.actual === a.actual && r.from === a.from && r.baseFee === a.baseFee)) return refuse("SIM_PROVIDER_DISAGREE");
  const headBlock = maxBig([block.number, ...answered.map((r) => r.headBlock)]);
  if (headBlock - block.number > maxBlockLag) return refuse("SIM_BLOCK_STALE", `head ${headBlock} > simulated ${block.number}`);
  const grossProfitWei = typeof built.v3.profitToWei === "function" ? built.v3.profitToWei(a.actual) : null;
  if (typeof grossProfitWei !== "bigint") return refuse("SIM_PROFIT_WEI_UNKNOWN", "cannot convert the probed profit to native wei");
  return {
    simulation: {
      schema: SIM_EVIDENCE_SCHEMA, simEngine: "local_eth_call", simReverted: false,
      // gas: the highest estimate any provider gave; price: the block's base fee carried one block up (EIP-1559 +12.5%)
      gasUsed: maxBig(answered.map((r) => r.gasUsed)), gasPriceWei: (a.baseFee * 1_125n + 999n) / 1_000n, baseFeePerGasWei: a.baseFee,
      grossProfitWei, profitRaw: a.actual, profitToken: built.v3.profitToken ?? null, minProfitFloorRaw: built.v3.floor,
      blockNumber: block.number, blockHash: block.hash, headBlock, simTsMs: Math.floor(now()), providers, from: a.from, to: built.to,
    },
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
    const scan = (Array.isArray(scans) ? scans : []).find((s) => s?.scanner === "oracle_lag");
    const plans = (Array.isArray(scan?.plans) ? scan.plans : []).filter((p) => p?.kind === "ORACLE_LAG_PRESTAGE_PLAN" && typeof p.opportunityId === "string" && p.oracleEvidence);
    await Promise.all(plans.map(async (plan) => {
      const by = evidence?.byOpportunity;
      const at = by && Object.hasOwn(by, plan.opportunityId) ? by[plan.opportunityId]?.provenance?.chainlink : null;
      if (typeof at?.blockNumber !== "bigint" || at.blockNumber <= 0n || !HASH_RE.test(String(at.blockHash))) return out.set(plan, refuse("SIM_EVIDENCE_BLOCK_UNKNOWN"));
      if (at.chainId !== scan.chainId || at.blockNumber !== scan.summary?.blockNumber) return out.set(plan, refuse("SIM_BLOCK_MISMATCH", "evidence block is not the scan block"));
      let res;
      try {
        const built = buildPlan({ scanner: scan.scanner, chainId: scan.chainId, plan });
        if (!built?.plan) return out.set(plan, refuse(built?.reason || "SIM_ROUTE_REFUSED", built?.detail));
        res = await simulatePlanAtBlock({ probes, built: built.plan, block: { number: at.blockNumber, hash: at.blockHash }, fromHint: operators.get(built.plan.to) ?? null, maxBlockLag, now });
        if (res.simulation) operators.set(built.plan.to, res.simulation.from);
      } catch (e) {
        res = refuse("SIM_FAILED", e?.code || e?.message);
      }
      return out.set(plan, res);
    }));
    return out;
  };
}
