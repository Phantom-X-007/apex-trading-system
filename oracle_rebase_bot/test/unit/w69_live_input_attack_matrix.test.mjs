/**
 * W69 live-input attack matrix, oracle_rebase_bot (Lane B, tests only: no production file is touched).
 *
 * Every live on-chain reader of this bot's oracle-lag lane against every attack class of
 * tests/node/live_input_attack_sim.mjs. Rows:
 *   1. oracle_lag_live_inputs.createLiveOracleLagEvidenceSource (the #802 >= 2-provider attested Chainlink round read at
 *      the scan's block + the Hermes quote at that block's time), decided at the runner's evidence gate
 *      (attachOracleEvidenceToScans + applyOracleRebaseEvidenceGates, exactly as runCycle composes them)
 *   2. oracle_lag_watcher.scanOracleLag (the cycle's on-chain Chainlink read at a live head) composed with row 1 and
 *      the gate, as runCycle runs them: the scan RPC and the evidence probes come from the SAME ORACLE_LAG_RPC_URLS
 * A cell is decided at the evidence gate: did an ORACLE_LAG_PRESTAGE_PLAN priced on the attacker's data pass it (the
 * gate's accepted entries are the only ones that reach the signer session)? Offline: every RPC is the simulator and the
 * Hermes stream is a local stub; nothing is signed or sent.
 */
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after } from "node:test";

import { createLiveOracleLagEvidenceSource, oracleLagEvidenceProbes } from "../../oracle_lag_live_inputs.mjs";
import { scanOracleLag } from "../../oracle_lag_watcher.mjs";
import { applyOracleRebaseEvidenceGates, attachOracleEvidenceToScans, oracleRebaseCandidates } from "../../oracle_rebase_runner.mjs";
import { createHeadLiveness, makeFailoverRpc } from "../../rpc_safety.mjs";
import {
  GWEI, MC3, MULTICALL3, SEL, chainlinkFeed, createEvmNode, createEvmWorld, decodeAggregate3Result, defineAttackMatrix, encodeAggregate3Result, evmFetch, evmPersona,
  na, observe, outcome, quantity, refused,
} from "../../../tests/node/live_input_attack_sim.mjs";

const T0 = 1_800_000_000; // the cycle clock (s); the head is 2 s old
const NOW_MS = T0 * 1_000;
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === "bigint" ? String(v) : v));
const DUMP = process.env.APEX_ATTACK_MATRIX_DUMP === "1";
const dump = (label, v) => { if (DUMP) process.stderr.write(`[dump] ${label}: ${jsonBig(v).slice(0, 1500)}\n`); };

// ---- the honest chain-1 state ----------------------------------------------------------------------------------------
const FEED = "0x5f4ec3df9cbd43714fe2740f5e3616155c5b8419"; // Chainlink ETH/USD
const ID = "eth-lag";
const FEED_ROW = { opportunityId: ID, asset: "ETH", oracleKind: "chainlink", feedAddress: FEED, decimals: 8, deviationThresholdBp: 50, heartbeatS: 3600, preStageLeadS: 30 };
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), "apex-w69-matrix-oracle-"));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));
const FEEDS_FILE = path.join(TMP, "feeds.json");
fs.writeFileSync(FEEDS_FILE, JSON.stringify([FEED_ROW]));
const URLS = ["https://eth-a.example-one.invalid/k", "https://eth-b.example-two.invalid/k"];
const ONE_HOST = ["https://eth-a.onehost.io/k", "https://eth-b.onehost.io/k"];
const CFG = {
  enabled: true, chainId: 1, chainName: "ethereum", feedsFile: FEEDS_FILE, rpcUrls: URLS, refQuotesFile: "", hlInfoUrl: "", rpcBatchSize: 32, rpcConcurrency: 4,
  minNetProfitUsdMicro: 5_000_000n, maxRefAgeMs: 15_000n, maxStaleGraceS: 60n, maxHeadAgeMs: 30_000n,
};

/** Chain 1 with Chainlink ETH/USD at `usd`, last updated `lagS` before every block (so state drifts per block). */
function world({ usd = 3_000n, lagS = 600n } = {}) {
  return createEvmWorld({ chainId: 1, headNumber: 22_000_000n, headTimestampS: BigInt(T0 - 2), baseFeeWei: 20n * GWEI, contracts: new Map([[FEED, chainlinkFeed({ price: usd * 10n ** 8n, lagS })]]) });
}
/** The forged view a hostile provider serves: Chainlink ETH/USD at $2,900 (a 3.4 % "lag" against a $3,000 reference). */
const forgedFeed = (m) => m.set(FEED, chainlinkFeed({ price: 2_900n * 10n ** 8n, lagS: 600n }));

/**
 * The Pyth Hermes stream as the runner holds it (getFreshMids for the scan, trustedTimes for head liveness,
 * getFreshPythQuotes for the evidence). `usd`: the reference price; `publishTimeS`: its publisher time; `conf`.
 * EDGE (= $3,060 against an honest $3,000 chain: a real 2 % lag) and FLAT (= $3,000: nothing to do) are the two worlds.
 */
function hermes({ usd = 3_060n, publishTimeS = BigInt(T0 - 3), conf = 100_000_000n } = {}) {
  const price = usd * 10n ** 8n;
  const heldMs = 500n;
  const quote = { priceId: `0x${"ff".repeat(32)}`, price, conf, expo: -8, publishTimeS, heldMs };
  return {
    protocol: "pyth_hermes",
    getFreshMids: () => ({ source: "ws_pyth_hermes", mids: { ETH: { priceWad: price * 10n ** 10n, timestampMs: BigInt(NOW_MS) - heldMs, publishTimeS } } }),
    trustedTimes: () => [{ timeS: publishTimeS, heldMs }],
    getFreshPythQuotes: ({ atOrBeforeS = null } = {}) => (atOrBeforeS === null || publishTimeS <= atOrBeforeS ? { ETH: quote } : {}),
  };
}
const EDGE = () => hermes();
const FLAT = () => hermes({ usd: 3_000n });

/** The evidence source + the runner's gate over one oracle-lag scan: { evidence, gate, verdict }. */
async function gateScan(scan, { urls = URLS, nodes, stream }) {
  const fetchImpl = evmFetch(new Map(urls.map((u, i) => [u, nodes[i] ?? nodes[0]])));
  const src = createLiveOracleLagEvidenceSource({ cfg: { ...CFG, rpcUrls: urls }, probes: oracleLagEvidenceProbes(urls, { fetchImpl }), refStream: () => stream, now: () => NOW_MS });
  const evidence = await src({ scans: [scan] });
  const { planVerdicts } = attachOracleEvidenceToScans({ scans: [scan], evidence });
  const gate = applyOracleRebaseEvidenceGates({ candidates: oracleRebaseCandidates([scan]), scans: [scan], evidence, planVerdicts });
  return { evidence, gate };
}
const gateFp = (scan, { evidence, gate }) => jsonBig({
  results: (scan.results ?? []).map((r) => [r.opportunityId, r.onChainPriceWad ?? null, r.skipReason ?? null, r.netProfitUsdMicro ?? null]),
  oracle: Object.fromEntries(Object.entries(evidence.byOpportunity).map(([k, v]) => [k, v.oracle ? { cl: v.oracle.chainlink, py: v.oracle.pyth, nowS: v.oracle.nowS } : v])),
  accepted: gate.accepted.map((a) => a.plan.opportunityId),
});
/** The gate's verdict: identical to the all-honest run = NO_EFFECT; a pass on other data = ACCEPTED; else the veto. */
function gateVerdict(scan, res, honestFp) {
  const fp = gateFp(scan, res);
  dump("gate", { fp, evaluations: res.gate.evaluations });
  if (honestFp !== null && fp === honestFp) return outcome.noEffect("the evidence gate saw exactly the all-honest run's inputs and verdict");
  if (res.gate.accepted.length) return outcome.accepted(`plan(s) ${res.gate.accepted.map((a) => a.plan.opportunityId).join(",")} passed the evidence gate on: ${fp.slice(0, 220)}`);
  const veto = res.gate.evaluations.find((e) => e.status === "VETOED");
  if (veto) return outcome.refused(veto.reason);
  const skip = (scan.results ?? []).find((r) => r.skipReason)?.skipReason;
  return outcome.refused(skip ?? "NO_PLAN", fp.slice(0, 160));
}

// =====================================================================================================================
// Row 1: createLiveOracleLagEvidenceSource (+ the runner's evidence gate)
// =====================================================================================================================
/** The oracle-lag scan's own output for the honest head (what the evidence source is handed). */
const scanAt = (block) => ({
  scanner: "oracle_lag", chainId: 1, summary: { blockNumber: block.number, blockTimestampS: block.timestamp },
  results: [], plans: [{ kind: "ORACLE_LAG_PRESTAGE_PLAN", scanner: "oracle_lag", opportunityId: ID, asset: "ETH", chain: "ethereum", chainId: 1, grossProfitUsdMicro: 2_000_000_000n, totalCostUsdMicro: 100_000_000n, netProfitUsdMicro: 1_900_000_000n }],
});
async function evidenceRun({ w, nodes, stream = EDGE(), urls = URLS, block = null }) {
  const scan = scanAt(block ?? w.canon.headBlock());
  return { scan, res: await gateScan(scan, { urls, nodes, stream }) };
}
async function evidenceAttack(build, { stream = EDGE, attackStream = stream, urls = URLS, block = null, lagS = 600n } = {}) {
  const hw = world({ lagS });
  const honest = await evidenceRun({ w: hw, nodes: [evmPersona.honest(hw), evmPersona.honest(hw)], stream: stream() });
  const honestFp = gateFp(honest.scan, honest.res);
  const w = world({ lagS });
  return observe(async () => {
    const { nodes, at } = build(w);
    return evidenceRun({ w, nodes, stream: attackStream(), urls, block: block ? block(w) : at ?? null });
  }, ({ scan, res }) => gateVerdict(scan, res, honestFp));
}

/** A node that answers eth_getBlockByNumber(N) with `claim(json, block)` for every tag (not only latest). */
const claimsEvery = (w, claim, name = "claims-every") => createEvmNode({ view: w.canon, name, hooks: { claim: (j, { block }) => claim(j, block) } });
/** A node whose aggregate3 answer is rewritten by `rows(rows)` (decoded [{ success, returnData }]). */
const rewritesBatch = (w, rows, name = "rewrites-batch") => createEvmNode({
  view: w.canon, name,
  hooks: { result: (hex, { tx }) => (String(tx.to).toLowerCase() === MULTICALL3 && String(tx.data).startsWith(MC3.aggregate3) ? encodeAggregate3Result(rows(decodeAggregate3Result(hex))) : hex) },
});

const liveInputsRow = {
  id: "oracle_rebase_bot/oracle_lag_live_inputs.createLiveOracleLagEvidenceSource (-> evidence gate)",
  decision: "the Chainlink round and Hermes quote buildOracleLagEvidence verifies; only a qualified ORACLE_LAG_PRESTAGE_PLAN passes the gate to the signer",
  baseline: async () => {
    const w = world();
    const { scan, res } = await evidenceRun({ w, nodes: [evmPersona.honest(w), evmPersona.honest(w)] });
    if (res.gate.accepted.length !== 1) throw new Error(`an honest 2 % lag must pass the evidence gate: ${gateFp(scan, res)} ${jsonBig(res.gate.evaluations)}`);
    const f = world();
    const flat = await evidenceRun({ w: f, nodes: [evmPersona.honest(f), evmPersona.honest(f)], stream: FLAT() });
    if (flat.res.gate.accepted.length !== 0) throw new Error("no divergence must be no qualified plan");
  },
  cells: {
    SINGLE_PROVIDER: refused("ONCHAIN_UNATTESTED", () => evidenceAttack((w) => {
      const hostile = evmPersona.forked(w, { contracts: forgedFeed });
      return { nodes: [hostile, hostile], at: hostile.view.headBlock() };
    }, { urls: ONE_HOST })),
    FORKED_HEAD: refused("ONCHAIN_BLOCK_NOT_CANONICAL", () => evidenceAttack((w) => {
      const hostile = evmPersona.forked(w, { contracts: forgedFeed });
      return { nodes: [hostile, evmPersona.honest(w)], at: hostile.view.headBlock() };
    })),
    STALE_HEAD: refused("ONCHAIN_HEAD_STALE", () => evidenceAttack((w) => ({ nodes: [evmPersona.honest(w), evmPersona.honest(w)] }), {
      // the scan was served the block 25 back (5 minutes old, its true time) as latest; both evidence providers have it
      block: (w) => w.canon.block(w.canon.head - 25n),
    })),
    UNATTESTED_READ: refused("ONCHAIN_UNATTESTED", () => evidenceAttack((w) => ({
      // one provider answers block N but its aggregate3 at N reverts: it attests nothing, and one witness is not two
      nodes: [createEvmNode({ view: w.canon, name: "mc-reverts", hooks: { request: (m) => (m === "eth_call" ? { error: { code: 3, message: "execution reverted", data: "0x" } } : undefined) } }), evmPersona.honest(w)],
    }))),
    LIAR_WINS_PIN: refused("ONCHAIN_BLOCK_NOT_CANONICAL", () => evidenceAttack((w) => ({
      // the pin is the scan's own block N; a provider that answers it as number N-1 (real hash and time) contradicts
      nodes: [claimsEvery(w, (j, b) => ({ ...j, number: quantity(b.number - 1n) })), evmPersona.honest(w)],
    }))),
    BASE_FEE_SPOOF: na("the evidence reads no fee field: only block number, hash, timestamp and two AggregatorV3 views"),
    OLD_CANONICAL_REPLAY: refused("ONCHAIN_BLOCK_NOT_CANONICAL", () => evidenceAttack((w) => ({
      // a provider answers block N with the canonical hash and time of the block 50 back
      nodes: [claimsEvery(w, (j, b) => { const old = w.canon.block(b.number - 50n); return { ...j, hash: old.hash, parentHash: old.parentHash, timestamp: quantity(old.timestamp) }; }), evmPersona.honest(w)],
    }))),
    PIN_IGNORED: refused("ONCHAIN_PROVIDER_DISAGREE", () => evidenceAttack((w) => ({ nodes: [evmPersona.pinIgnorer(w), evmPersona.honest(w)] }))),
    REORG_BETWEEN_READS: refused("ONCHAIN_PROVIDER_DISAGREE", () => evidenceAttack((w) => ({ nodes: [evmPersona.reorgBetweenReads(w, { contracts: forgedFeed }), evmPersona.honest(w)] }))),
    NULL_FIELD_COERCION: refused("ONCHAIN_READ_MALFORMED", () => evidenceAttack((w) => ({
      // latestRoundData() succeeds with EMPTY data on one provider: never a zero answer / zero updatedAt
      nodes: [evmPersona.emptyReturn(w, { match: (c) => c.target === FEED && c.callData.startsWith(SEL.latestRoundData) }), evmPersona.honest(w)],
    }))),
    LOOKALIKE_OBJECT: na("no contract identity comes from chain or provider: the feed address is the owner's ORACLE_LAG_FEEDS_FILE row (decimals cross-checked)"),
    OMITTED_ROWS: refused("ONCHAIN_UNATTESTED", () => evidenceAttack((w) => ({
      // one provider drops the decimals() row from the aggregate3 answer: a short batch is no attestation
      nodes: [rewritesBatch(w, (rows) => rows.slice(0, -1), "drops-row"), evmPersona.honest(w)],
    }))),
    PAGE_CAP_SPLIT: na("no paginated or top-N read: two keyed views per configured feed in one fixed-arity batch"),
    PRE_EVENT_STAMP: refused("REFERENCE_OLDER_THAN_ORACLE", () => evidenceAttack((w) => ({ nodes: [evmPersona.honest(w), evmPersona.honest(w)] }), {
      // the feed updated 2 s before block N; the only Hermes quote held is stamped 3 s before N: before the update
      stream: EDGE, lagS: 2n, attackStream: () => hermes({ publishTimeS: BigInt(T0 - 5) }),
    })),
    LYING_ARMED_PROOF: na("the oracle-lag lane has no armed-start on-chain proof: every cycle is attested by the >= 2-provider read itself"),
  },
};

// =====================================================================================================================
// Row 2: scanOracleLag (the cycle scan) -> evidence source -> evidence gate
// =====================================================================================================================
/** One cycle's oracle-lag lane: the scan on the failover client over `nodes` (primary first), then row 1 and the gate. */
async function cycle({ nodes, stream, urls = URLS }) {
  const fetchImpl = evmFetch(new Map(urls.map((u, i) => [u, nodes[i] ?? nodes[0]])));
  const rpc = makeFailoverRpc(urls, { expectChainId: 1, fetchImpl, retries: 0, now: () => NOW_MS });
  const scan = await scanOracleLag({ cfg: { ...CFG, rpcUrls: urls }, rpc, refStream: stream, fetchImpl, nowMs: NOW_MS, clockMs: () => NOW_MS, headLiveness: createHeadLiveness() });
  if (scan.status !== "OK") return { scan, res: null };
  return { scan, res: await gateScan(scan, { urls, nodes, stream }) };
}
const cycleVerdict = ({ scan, res }, honestFp) => {
  if (!res) return outcome.refused(scan.error ?? scan.status, scan.summary?.detail);
  return gateVerdict(scan, res, honestFp);
};
/** Play `build(w) -> nodes` on a fresh world, against the all-honest run of the same world and stream. */
async function cycleAttack(build, { stream = FLAT, attackStream = stream, urls = URLS, lagS = 600n } = {}) {
  const hw = world({ lagS });
  const honest = await cycle({ nodes: [evmPersona.honest(hw), evmPersona.honest(hw)], stream: stream() });
  const honestFp = honest.res ? gateFp(honest.scan, honest.res) : null;
  const w = world({ lagS });
  return observe(() => cycle({ nodes: build(w), stream: attackStream(), urls }), (r) => cycleVerdict(r, honestFp));
}

const watcherRow = {
  id: "oracle_rebase_bot/oracle_lag_watcher.scanOracleLag (-> evidence source -> evidence gate)",
  decision: "which feeds get an ORACLE_LAG_PRESTAGE_PLAN this cycle (scan block, Chainlink answer, trigger) before the evidence gate decides it",
  baseline: async () => {
    const w = world();
    const r = await cycle({ nodes: [evmPersona.honest(w), evmPersona.honest(w)], stream: EDGE() });
    if (!r.res || r.scan.plans.length !== 1 || r.res.gate.accepted.length !== 1) throw new Error(`an honest 2 % lag must be planned and pass the gate: ${jsonBig({ scan: r.scan.summary, err: r.scan.error, ev: r.res?.gate.evaluations })}`);
    const f = world();
    const flat = await cycle({ nodes: [evmPersona.honest(f), evmPersona.honest(f)], stream: FLAT() });
    if (!flat.res || flat.scan.plans.length !== 0) throw new Error(`no divergence must be no plan: ${jsonBig(flat.scan.results)}`);
  },
  cells: {
    SINGLE_PROVIDER: refused("ONCHAIN_UNATTESTED", () => cycleAttack((w) => {
      // both ORACLE_LAG_RPC_URLS on one registrable domain, serving one fork with a $2,900 feed: the scan plans from it
      const hostile = evmPersona.forked(w, { contracts: forgedFeed });
      return [hostile, hostile];
    }, { urls: ONE_HOST })),
    FORKED_HEAD: refused("ONCHAIN_BLOCK_NOT_CANONICAL", () => cycleAttack((w) => [evmPersona.forked(w, { contracts: forgedFeed }), evmPersona.honest(w)])),
    STALE_HEAD: refused("STALE_HEAD", () => cycleAttack((w) => [evmPersona.stale(w), evmPersona.honest(w)], { stream: EDGE })),
    UNATTESTED_READ: refused("ONCHAIN_PROVIDER_DISAGREE", () => cycleAttack((w) => {
      // the in-batch head getters revert (the scan falls back to header + pinned read) and the pinned read runs on a
      // forged sibling of N: the scan plans from $2,900; the evidence re-reads N on both providers
      const sibling = w.fork("reorg", { contracts: forgedFeed, depth: 1n });
      return [createEvmNode({
        view: w.canon, name: "unattested-forged",
        hooks: {
          exec: ({ block }) => (block.number >= sibling.forkAt ? sibling.block(block.number) : block),
          row: (row, { target, callData }) => (target === MULTICALL3 && callData !== MC3.aggregate3 ? { success: false, returnData: "0x" } : row),
        },
      }), evmPersona.honest(w)];
    })),
    LIAR_WINS_PIN: refused(/^NO_EFFECT: /, () => cycleAttack((w) => [evmPersona.headerLiar(w, { lie: (j, b) => ({ ...j, number: quantity(b.number - 1n) }) }), evmPersona.honest(w)], { stream: EDGE })),
    BASE_FEE_SPOOF: na("the oracle-lag scan reads no fee field: gas is the feeds file's gasCostUsd, the head is Multicall3's in-batch number and time"),
    OLD_CANONICAL_REPLAY: refused(/^NO_EFFECT: /, () => cycleAttack((w) => [evmPersona.replayer(w, { back: 50n, claimBack: 1n }), evmPersona.honest(w)], { stream: EDGE })),
    // the scan's in-batch head is the node's moving head N+1, which neither evidence provider can serve as block N+1
    PIN_IGNORED: refused("ONCHAIN_UNATTESTED", () => cycleAttack((w) => [evmPersona.pinIgnorer(w), evmPersona.honest(w)], { stream: EDGE })),
    REORG_BETWEEN_READS: refused("ONCHAIN_PROVIDER_DISAGREE", () => cycleAttack((w) => [evmPersona.reorgBetweenReads(w, { contracts: forgedFeed }), evmPersona.honest(w)])),
    NULL_FIELD_COERCION: refused("HERMES_MALFORMED", () => cycleAttack((w) => [evmPersona.honest(w), evmPersona.honest(w)], {
      // Gemini #802: the Hermes quote's conf is null (never 0 = "no confidence width")
      stream: EDGE, attackStream: () => hermes({ conf: null }),
    })),
    LOOKALIKE_OBJECT: na("no contract identity comes from chain or provider: the feed address is the owner's ORACLE_LAG_FEEDS_FILE row"),
    OMITTED_ROWS: refused("MULTICALL_LENGTH_MISMATCH", () => cycleAttack((w) => [rewritesBatch(w, (rows) => rows.slice(0, -1), "drops-row"), evmPersona.honest(w)], { stream: EDGE })),
    PAGE_CAP_SPLIT: na("no paginated or top-N read: one latestRoundData (+ decimals) per configured feed, chunked by the owner's batch size"),
    PRE_EVENT_STAMP: refused("REF_OLDER_THAN_ORACLE", () => cycleAttack((w) => [evmPersona.honest(w), evmPersona.honest(w)], {
      // the feed updated 2 s before the head; the Hermes reference is stamped 3 s before the head: before the update
      stream: EDGE, lagS: 2n, attackStream: () => hermes({ publishTimeS: BigInt(T0 - 5) }),
    })),
    LYING_ARMED_PROOF: na("the oracle-lag lane has no armed-start on-chain proof: the armed head witness is the Hermes stream, not an RPC answer"),
  },
};

defineAttackMatrix({ bot: "oracle_rebase_bot", readers: [liveInputsRow, watcherRow] });
