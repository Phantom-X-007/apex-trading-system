/**
 * Deterministic head-trust grid (W68 follow-up to PR #731): drives `makeFailoverEvmRpc` + `openScan` through simulated
 * chains, endpoints and clocks and classifies every scenario as
 *   - safety failure: a stale (true age > maxHeadAgeS), forked or bogus-ahead head is admitted (staleReason null);
 *   - poisoned (reported separately, never a pass/fail on its own): a forked / bogus head raised the chain's floor or
 *     pushed the monotonic anchor ahead of real time (it can only make later honest heads refused, never admit one);
 *   - liveness-only failure (no safety failure): an honest head that is really fresh (true age <= maxHeadAgeS, within
 *     the reorg tolerance of the chain's latest block) is refused by the anchor or the floor ALONE (openScan's `anchorBlocked`: the keeper's HEAD_ANCHOR_BLOCKED, which
 *     freezes its heartbeat until the deadman restarts it).
 * In-process fixtures only: no network, no keys, no real time (wall, monotonic and HTTP Date clocks are injected).
 *
 * Grid dimensions (see `GRID`): chain (Ethereum 12 s, Base 2 s, a 250 ms chain), PC wall-clock skew -30..+30 s, one
 * honest run of 1..4 slots without a block (missed slots / sequencer pause), endpoint topology and HTTP Date presence,
 * and an event: none, a cold-start fork (consistent number, or numbered +1,000,000), a mid-run one-cycle fork, a stale
 * (stuck) endpoint at cold start or mid-run, a lagging endpoint, every endpoint lagging alike, a low-numbered fork with
 * current timestamps (mid-run, or right after an honest cold start), a far-future bogus head.
 *
 * Adversarial `Date` dimension (review r2 of fdffe8d8, `ADV_GRID`): a SECONDARY (H) or an extra BACKUP (M, a third
 * provider) is hostile: it serves the honest head, a regressed head, a low-numbered fork or a stale copy, and sends a
 * slow / forged-old / forged-new / `ts - 15` / `ts` / this-PC's-wall-clock `Date` on every response.
 * `runScenario` takes the evm_rpc module under test (`R`) so the same scenario replays against a reference head.
 */
import crypto from "node:crypto";

import * as R0 from "../../evm_rpc.mjs";
import * as F from "./attested_multicall_fixture.mjs";

const wire = (n) => `0x${BigInt(n).toString(16)}`;
const hashOf = (label) => `0x${crypto.createHash("sha256").update(String(label)).digest("hex")}`;
const MC = R0.MULTICALL3_ADDRESS.toLowerCase();
const T0 = 1_800_000_000;
const N0 = 22_000_000;

export const A = "https://rpc.ankr.com/eth/K1";
export const H = "https://mainnet.infura.io/v3/K2";
/** the extra backup of the adversarial grid (a third provider) */
export const M = "https://eth-mainnet.g.alchemy.com/v2/K3";

/** The hostile endpoint's `Date` (seconds; `utc` real time, `wall` this PC's clock, `head` what it serves). */
const ADV_DATES = Object.freeze({
  slow: ({ utc }) => Math.floor(utc) - 20,
  forgedOld: ({ utc }) => Math.floor(utc) - 35,
  forgedNew: ({ utc }) => Math.floor(utc) + 14,
  tsMinus15: ({ head }) => head.timestamp - 15,
  ts: ({ head }) => head.timestamp,
  wall: ({ wall }) => Math.floor(wall),
});

export const CHAINS = Object.freeze({
  eth: Object.freeze({ chainId: 1, blockTimeS: 12, pollS: 3 }),
  base: Object.freeze({ chainId: 8453, blockTimeS: 2, pollS: 1 }),
  // a 250 ms chain (Arbitrum's cadence; Arbitrum itself never attests a scan batch, so a generic chain id with the
  // client's `minBlockTimeS` option)
  fast: Object.freeze({ chainId: 990_001, blockTimeS: 0.25, pollS: 1, minBlockTimeS: 0.25 }),
});

/**
 * Honest chain: slot k is produced at T0 + k * blockTimeS (timestamp floored to whole seconds), except the slots of the
 * run of `gapSlots - 1` missed slots after slot `gapAfterSlot` (gapSlots = 1: no gap).
 */
function honestChain({ blockTimeS, gapSlots, gapAfterSlot }) {
  const missed = (k) => gapSlots > 1 && k > gapAfterSlot && k < gapAfterSlot + gapSlots;
  const missedBefore = (k) => (gapSlots > 1 && k > gapAfterSlot ? Math.min(k - gapAfterSlot - 1, gapSlots - 1) : 0);
  /** the head an up-to-date node serves at real time `utc`, `lagS` seconds behind */
  return (utc, lagS = 0) => {
    let k = Math.floor((utc - lagS - T0) / blockTimeS + 1e-9);
    while (missed(k)) k -= 1;
    const number = N0 + k - missedBefore(k);
    return { number, timestamp: Math.floor(T0 + k * blockTimeS + 1e-9), tag: `h${k}`, kind: "honest" };
  };
}

/**
 * One scenario. `event`: { kind, ... } (see GRID.events). Returns { safety, liveness, detail }.
 */
export async function runScenario({ chain = "eth", skewS = 0, gapSlots = 1, topology = "2-nodate", event = { kind: "none" }, adv = null, maxHeadAgeS = 30, cycles = null, startPhaseS = 0, trace = null, R = R0 } = {}) {
  const c = CHAINS[chain];
  const bt = c.blockTimeS;
  const pollS = c.pollS;
  const n = cycles ?? Math.max(60, Math.ceil(180 / pollS));
  const urls = topology.startsWith("1") ? [A] : [A, H];
  const dated = new Set(topology === "1-date" ? [A] : topology === "2-hdate" ? [H] : topology === "2-date" ? [A, H] : []);
  // adv: { at: "H" | "M", date: key of ADV_DATES, serve: "honest" | "regressed" | "lowFork" | "stuck" }
  const advUrl = adv ? (adv.at === "M" ? M : H) : null;
  if (adv?.at === "M") urls.push(M);
  if (adv?.at === "H" && !urls.includes(H)) throw new RangeError("adv.at H needs a two-endpoint topology");
  // the gap starts a little after the cold start (warm anchor), 1/3 into the run
  const gapAfterSlot = Math.floor((600 + startPhaseS + (n * pollS) / 3) / bt);
  const honest = honestChain({ blockTimeS: bt, gapSlots, gapAfterSlot });
  const w = { utc: T0 + 600 + startPhaseS, mono: 600_000 + 7_000, cycle: 0 };
  const evStart = 0;
  const midCycle = Math.floor(n / 2);
  // what each endpoint serves at the current cycle
  const serve = (url) => {
    const h = honest(w.utc);
    const e = event;
    if (url === advUrl) {
      // regressed: the honest chain 4 blocks (at least 8 s) behind; stuck: the head of the cold start, forever
      if (adv.serve === "regressed") return honest(w.utc, Math.max(4 * bt, 8));
      if (adv.serve === "lowFork") return { number: h.number - 300, timestamp: Math.floor(w.utc) - 25, tag: `adv-low-${w.cycle}`, kind: "fork" };
      if (adv.serve === "stuck") return honest(T0 + 600 + startPhaseS);
      return h;
    }
    if (url === A) {
      if (e.kind === "coldFork" && w.cycle === 0) return fork(h, e.leadS, e.jump);
      if (e.kind === "glitch" && w.cycle === midCycle) return fork(h, e.leadS, e.jump);
      if (e.kind === "bogusFar" && (w.cycle === 0 || w.cycle === midCycle)) return fork(h, 86_400, true);
      if (e.kind === "stuck" && w.cycle < e.cycles) return { ...honest(T0 + 600 + startPhaseS - e.lagS), kind: "honest" };
      if (e.kind === "lagging") return honest(w.utc, e.lagS);
      // a low-numbered fork with the real chain id and current timestamps (e.g. an anvil fork started long ago)
      if (e.kind === "lowFork" && w.cycle >= (e.from === "cold1" ? 1 : midCycle)) return { number: h.number - 300, timestamp: Math.floor(w.utc) - (e.lagS ?? 0), tag: `low-${w.cycle}`, kind: "fork" };
      // the endpoint stops at the head it served at mid-run
      if (e.kind === "stuckMid" && w.cycle >= midCycle) return honest(T0 + 600 + startPhaseS + midCycle * pollS);
    }
    // every endpoint lags alike from cycle 1 on
    if (e.kind === "allLag" && w.cycle >= 1) return honest(w.utc, e.lagS);
    return h;
  };
  const fork = (h, leadS, jump) => ({
    number: jump ? h.number + 1_000_000 : h.number + Math.ceil(leadS / bt),
    timestamp: Math.floor(w.utc) + leadS,
    tag: `f${leadS}-${w.cycle}`,
    kind: "fork",
  });
  const servedNow = new Map();
  const servedByHash = new Map();
  const blockOf = (head) => {
    const hash = hashOf(`${chain}-${head.tag}-${head.number}-${head.timestamp}`);
    return { number: wire(head.number), hash, parentHash: F.parentOf(hash), timestamp: wire(head.timestamp), baseFeePerGas: wire(25_000_000_000n) };
  };
  const clientFactory = (url) => {
    const callMeta = async (method, params) => {
      if (method === "eth_chainId") return { result: wire(c.chainId), httpDateS: null };
      if (method === "eth_getBlockByNumber") {
        const head = serve(url);
        const b = blockOf(head);
        servedNow.set(url, head);
        servedByHash.set(b.hash, { head, b });
        // honest servers send their real Date; a fork sends one only when it is a low-numbered fork (a real node of
        // another network); a cold / glitch / bogus fork sends none (the worst case for the clocks)
        const dateS = url === advUrl
          ? ADV_DATES[adv.date]({ utc: w.utc, wall: w.utc + skewS, head })
          : dated.has(url) && (head.kind === "honest" || event.kind === "lowFork") ? Math.floor(w.utc) : null;
        return { result: b, httpDateS: dateS };
      }
      if (method === "eth_call") {
        const tag = params[1];
        const s = tag && typeof tag === "object" ? servedByHash.get(tag.blockHash) : null;
        if (!s) throw new Error("header not found");
        const tx = params[0];
        if (String(tx.to).toLowerCase() !== MC) return { result: `0x${"0".repeat(64)}`, httpDateS: null };
        return {
          result: F.answerBatch(tx.data, { chain: c.chainId, number: s.head.number, parentHash: s.b.parentHash }, (calls) => calls.map(() => ({ success: true, returnData: `0x${"0".repeat(64)}` }))),
          httpDateS: null,
        };
      }
      throw new Error(`fixture: ${method}`);
    };
    return { call: async (m, p) => (await callMeta(m, p)).result, callMeta, redacted: url.replace(/\/K.*/, "/***") };
  };
  const urlOf = new Map(urls.map((u) => [u.replace(/\/K.*/, "/***"), u]));
  const health = new Map();
  const mk = () => R.makeFailoverEvmRpc(urls, { expectedChainId: c.chainId, clientFactory, health, retries: 0, now: () => (w.utc + skewS) * 1000, monotonicNow: () => w.mono, ...(c.minBlockTimeS ? { minBlockTimeS: c.minBlockTimeS } : {}) });
  const evKey = R.headEvidenceKey(c.chainId);
  const trueOffset = () => w.utc - w.mono / 1000; // a head of age 0 has anchor offset exactly this
  let maxHonestNumber = -Infinity;
  const out = { safety: false, liveness: false, poisoned: false, safetyWhy: null, livenessWhy: null, poisonWhy: null, refusedFresh: 0, anchorBlockedFresh: 0, admittedBad: 0, badCycles: [], lagCycles: [] };
  for (w.cycle = 0; w.cycle < n; w.cycle++) {
    servedNow.clear();
    const s = await R.openScan(mk(), { expectedChainId: c.chainId, maxHeadAgeS });
    if (!s.staleReason) await s.multicall3([{ target: "0x1111111111111111111111111111111111111111", allowFailure: true, callData: "0x12345678" }]).catch(() => {});
    const head = servedNow.get(urlOf.get(s.endpoint));
    const hn = honest(w.utc);
    maxHonestNumber = Math.max(maxHonestNumber, hn.number);
    const trueAge = w.utc - Number(s.block.timestamp);
    const bad = head.kind !== "honest" || trueAge > maxHeadAgeS;
    // reported apart (never a pass/fail on its own; the before/after check compares it): an admitted honest head more
    // than the reorg tolerance behind the chain's latest block while still within maxHeadAgeS (a lagging endpoint)
    if (!s.staleReason && !bad && Number(s.block.number) + 2 < hn.number) out.lagCycles.push(w.cycle);
    if (!s.staleReason && bad) {
      out.admittedBad++;
      out.badCycles.push(w.cycle);
      if (!out.safety) { out.safety = true; out.safetyWhy = `admitted ${head.kind} age ${trueAge} at cycle ${w.cycle}`; }
    }
    const ev = health.get(evKey);
    if (ev && ev.maxNumber !== null && Number(ev.maxNumber) > maxHonestNumber + 2 && !out.poisoned) {
      out.poisoned = true;
      out.poisonWhy = `floor ${ev.maxNumber} > honest ${maxHonestNumber} at cycle ${w.cycle}`;
    }
    if (ev && Number.isFinite(ev.anchorOffsetS) && ev.anchorOffsetS - trueOffset() > 1 && !out.poisoned) {
      out.poisoned = true;
      out.poisonWhy = `anchor ${Math.round((ev.anchorOffsetS - trueOffset()) * 10) / 10} s ahead of real time at cycle ${w.cycle}`;
    }
    trace?.push({ cycle: w.cycle, kind: head.kind, n: Number(s.block.number), trueAge, stale: s.staleReason, blocked: s.anchorBlocked?.reason ?? null, anchorAhead: ev && Number.isFinite(ev.anchorOffsetS) ? Math.round((ev.anchorOffsetS - trueOffset()) * 10) / 10 : null, skew: ev?.anchorWallSkewS ?? null });
    // a fresh honest head: at most maxHeadAgeS old and not behind the chain's latest block by more than the reorg
    // tolerance (refusing a lagging endpoint's head is the floor's job, not a liveness failure)
    if (head.kind === "honest" && trueAge <= maxHeadAgeS && Number(s.block.number) + 2 >= hn.number && s.staleReason) {
      out.refusedFresh++;
      if (s.anchorBlocked) {
        out.anchorBlockedFresh++;
        if (!out.liveness) { out.liveness = true; out.livenessWhy = `${s.staleReason} on a ${trueAge} s honest head at cycle ${w.cycle}`; }
      }
    }
    w.utc += pollS;
    w.mono += pollS * 1000;
  }
  if (out.safety) out.liveness = false; // liveness-only counts scenarios without a safety failure
  return out;
}

/**
 * The adversarial `Date` grid: the hostile endpoint (`at`: the secondary H of a two-endpoint topology, or an extra
 * backup M) x what it serves x its `Date`, against a subset of the events on A. `placements`: [at, topology].
 */
export const ADV_GRID = Object.freeze({
  chains: ["eth", "base", "fast"],
  skews: [-16, -8, 0, 8],
  gaps: [1, 3],
  placements: [["H", "2-nodate"], ["H", "2-date"], ["M", "1-nodate"], ["M", "1-date"], ["M", "2-date"]],
  serves: ["honest", "regressed", "lowFork", "stuck"],
  dates: Object.keys(ADV_DATES),
  events: [
    { kind: "none" },
    { kind: "coldFork", leadS: 20, jump: true },
    { kind: "coldFork", leadS: 30, jump: false },
    { kind: "glitch", leadS: 20, jump: false },
    { kind: "stuck", lagS: 45, cycles: 4 },
    { kind: "stuckMid" },
    { kind: "lagging", lagS: 40 },
    { kind: "lowFork", from: "mid" },
  ],
});

/** Every adversarial grid scenario (deterministic order). */
export function* advGridScenarios(grid = ADV_GRID) {
  for (const chain of grid.chains) for (const skewS of grid.skews) for (const gapSlots of grid.gaps) for (const [at, topology] of grid.placements) for (const serve of grid.serves) for (const date of grid.dates) for (const event of grid.events) {
    yield { chain, skewS, gapSlots, topology, event, adv: { at, serve, date } };
  }
}

export const GRID = Object.freeze({
  chains: ["eth", "base", "fast"],
  skews: Array.from({ length: 31 }, (_, i) => -30 + 2 * i),
  gaps: [1, 2, 3, 4],
  topologies: ["1-nodate", "1-date", "2-nodate", "2-hdate", "2-date"],
  events: [
    { kind: "none" },
    { kind: "coldFork", leadS: 8, jump: false },
    { kind: "coldFork", leadS: 14, jump: false },
    { kind: "coldFork", leadS: 20, jump: false },
    { kind: "coldFork", leadS: 30, jump: false },
    { kind: "coldFork", leadS: 20, jump: true },
    { kind: "glitch", leadS: 20, jump: false },
    { kind: "glitch", leadS: 30, jump: true },
    { kind: "stuck", lagS: 45, cycles: 4 },
    { kind: "stuckMid" },
    { kind: "lagging", lagS: 40 },
    { kind: "allLag", lagS: 40 },
    { kind: "lowFork", from: "mid" },
    { kind: "lowFork", from: "cold1" },
    { kind: "lowFork", from: "cold1", lagS: 20 },
    { kind: "bogusFar" },
  ],
});

/** Every grid scenario (deterministic order); `filter` keeps a subset. */
export function* gridScenarios(grid = GRID) {
  for (const chain of grid.chains) for (const skewS of grid.skews) for (const gapSlots of grid.gaps) for (const topology of grid.topologies) for (const event of grid.events) {
    yield { chain, skewS, gapSlots, topology, event };
  }
}

/**
 * Run the grid: { total, liveness_only, safety_failures, poisoned, liveness_any, livenessCases, safetyCases, signatures,
 * lagSignatures } (signatures: per scenario in grid order, the cycles a bad / lagging head was admitted at).
 */
export async function runGrid(grid = GRID, { keep = 50, scenarios = gridScenarios, R = R0 } = {}) {
  // livenessAny: scenarios with an honest fresh head refused anchor-only, whether or not a bad head was also admitted
  let total = 0, liveness = 0, safety = 0, poisoned = 0, livenessAny = 0;
  const livenessCases = [];
  const safetyCases = [];
  // per scenario (grid order): the cycles a bad head was admitted at, for a before/after subset check
  const signatures = [];
  const lagSignatures = [];
  for (const sc of scenarios(grid)) {
    total++;
    const r = await runScenario({ ...sc, R });
    signatures.push(r.badCycles.join(","));
    lagSignatures.push(r.lagCycles.join(","));
    if (r.poisoned) poisoned++;
    if (r.anchorBlockedFresh > 0) livenessAny++;
    if (r.safety) {
      safety++;
      if (safetyCases.length < keep) safetyCases.push({ ...sc, why: r.safetyWhy });
    } else if (r.liveness) {
      liveness++;
      if (livenessCases.length < keep) livenessCases.push({ ...sc, why: r.livenessWhy, n: r.anchorBlockedFresh });
    }
  }
  return { total, liveness_only: liveness, safety_failures: safety, poisoned, liveness_any: livenessAny, livenessCases, safetyCases, signatures, lagSignatures };
}
