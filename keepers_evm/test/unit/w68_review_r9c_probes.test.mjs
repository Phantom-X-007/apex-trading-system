/**
 * PR #731 review round 9c (cross-vendor reviewer's probes, kept as regression tests): a lone forked head on the active
 * endpoint near a 12 s slot end, after a missed slot, or while an honest backup is briefly penalised must never raise
 * the chain's floor or anchor; every honest cycle afterwards is admitted. In-process fixtures only, no network.
 */
import assert from "node:assert/strict";
import test from "node:test";

import * as R from "../../evm_rpc.mjs";
import * as F from "./attested_multicall_fixture.mjs";

const wire = (n) => `0x${BigInt(n).toString(16)}`;
const hashOf = (label) => `0x${Buffer.from(String(label)).toString("hex").padEnd(64, "0").slice(0, 64)}`;
const T0 = 1_800_000_000;
const MC = R.MULTICALL3_ADDRESS.toLowerCase();

function makeWorld({ urls, behaviour, blockTimeS = 12 }) {
  const w = { utc: T0, wall: T0, mono: 0, blockTimeS, headReqs: [], served: new Map() };
  w.honest = (lagBlocks = 0, tsJitterS = 0) => {
    const n = Math.floor((w.utc - T0) / blockTimeS) - lagBlocks;
    return { number: 21_000_000 + n, timestamp: Math.floor(T0 + n * blockTimeS) + tsJitterS, tag: `h${n}` };
  };
  const blockOf = (h) => ({ number: wire(h.number), hash: hashOf(`${h.tag}-${h.number}-${h.timestamp}`), parentHash: F.parentOf(hashOf(`${h.tag}-${h.number}-${h.timestamp}`)), timestamp: wire(h.timestamp), baseFeePerGas: wire(25_000_000_000n) });
  const clientFactory = (url) => {
    if (!w.served.has(url)) w.served.set(url, new Map());
    const served = w.served.get(url);
    const callMeta = async (method, params) => {
      if (method === "eth_chainId") return { result: wire(1), httpDateS: null };
      if (method === "eth_getBlockByNumber") {
        w.headReqs.push(url);
        const res = behaviour(url, w);
        if (res.error) throw Object.assign(new Error(res.error), { transport: true });
        const { head, dateS } = res;
        const b = blockOf(head);
        served.set(b.hash, { head, b });
        return { result: b, httpDateS: dateS == null ? null : Math.floor(dateS) };
      }
      if (method === "eth_call") {
        const tag = params[1];
        const want = tag && typeof tag === "object" ? tag.blockHash : null;
        const s = want ? served.get(want) : null;
        if (!s) throw new Error("header not found");
        const tx = params[0];
        if (String(tx.to).toLowerCase() !== MC) return { result: "0x" + "0".repeat(64), httpDateS: null };
        return { result: F.answerBatch(tx.data, { chain: 1, number: s.head.number, parentHash: s.b.parentHash }, (calls) => calls.map(() => ({ success: true, returnData: "0x" + "0".repeat(64) }))), httpDateS: null };
      }
      throw new Error(`fixture: ${method}`);
    };
    return { call: async (m, p) => (await callMeta(m, p)).result, callMeta, redacted: url.replace(/\/K.*/, "/***") };
  };
  w.health = new Map();
  w.mk = () => R.makeFailoverEvmRpc(urls, { expectedChainId: 1, clientFactory, health: w.health, retries: 0, now: () => w.wall * 1000, monotonicNow: () => w.mono });
  w.ev = () => w.health.get(R.headEvidenceKey(1));
  w.cycle = async ({ maxHeadAgeS = 30, touch = true } = {}) => {
    w.headReqs.length = 0;
    const s = await R.openScan(w.mk(), { expectedChainId: 1, maxHeadAgeS });
    const reqs = w.headReqs.length;
    if (touch && !s.staleReason) await s.multicall3([{ target: "0x1111111111111111111111111111111111111111", allowFailure: true, callData: "0x12345678" }]).catch(() => {});
    const ev = w.ev();
    return { n: Number(s.block.number), ts: Number(s.block.timestamp), utcAge: w.utc - Number(s.block.timestamp), ep: s.endpoint, stale: s.staleReason, blocked: s.anchorBlocked?.reason ?? null, reqs, floor: ev?.maxNumber == null ? null : Number(ev.maxNumber), skew: ev?.anchorWallSkewS ?? null, anchorOffset: ev?.anchorOffsetS ?? null };
  };
  w.advance = (dt, { mono = true, wall = true } = {}) => {
    w.utc += dt;
    if (mono) w.mono += dt * 1000;
    if (wall) w.wall += dt;
  };
  return w;
}

const A = "https://rpc.ankr.com/eth/K1";
const H = "https://mainnet.infura.io/v3/K2";

// Probe 1: Same repro_d_skew_poison scenario (ZERO HTTP errors ever, PC clock 100% accurate, 12s Ethereum blocks),
// except the +30s one-cycle glitch happens 11s into the 12s Ethereum slot (t = 131s instead of t = 123s),
// OR cold-start fork is +22s and glitch is 9s into the slot (t = 129s, 3s polling!).
async function probeSlotEndSkewNullPoison({ coldForkLead = 22, preCycles = 42, stepS = 3, glitchAdvanceS = 3, glitchForkNumber = null }) {
  let forkLead = coldForkLead;
  const w = makeWorld({
    urls: [A, H],
    behaviour: (url, w) => {
      if (url === A && forkLead !== null) {
        const h = w.honest(0, 0);
        return {
          head: {
            number: forkLead === 30 && glitchForkNumber ? glitchForkNumber : (h.number + Math.ceil(forkLead / 12)),
            timestamp: Math.floor(w.utc) + forkLead,
            tag: `f${forkLead}`,
          },
          dateS: null,
        };
      }
      return { head: w.honest(0, 0), dateS: null };
    },
  });
  const c0 = await w.cycle();
  forkLead = null;
  let refBefore = 0;
  for (let i = 0; i < preCycles; i++) {
    w.advance(stepS);
    if ((await w.cycle()).stale) refBefore++;
  }
  const evBefore = { ...w.ev() };
  w.advance(glitchAdvanceS);
  const honestBlockAgeAtGlitch = w.utc - w.honest(0, 0).timestamp;
  forkLead = 30;
  const g = await w.cycle();
  forkLead = null;
  const evAfter = { ...w.ev() };
  let refusedTotal = 0, streak = 0, k = 0;
  const reasons = {};
  for (; k < 9600 && streak < 20; k++) {
    w.advance(3);
    const r = await w.cycle();
    if (r.stale) {
      streak = 0;
      refusedTotal++;
      reasons[r.stale] = (reasons[r.stale] ?? 0) + 1;
    } else {
      streak++;
    }
  }
  const recoveredAfterS = streak >= 20 ? (k - 20) * 3 : "NEVER_WITHIN_8H";
  return {
    coldForkLead,
    glitchAtUtcOffsetS: w.utc - T0 - k * 3,
    honestBlockAgeAtGlitch,
    skewBeforeGlitch: evBefore.anchorWallSkewS,
    glitchChosenEndpoint: g.ep,
    glitchStale: g.stale,
    floorAfterGlitch: Number(evAfter.maxNumber),
    anchorLeadAfterGlitchS: Math.round(evAfter.anchorOffsetS + (preCycles * stepS + glitchAdvanceS) - (T0 + preCycles * stepS + glitchAdvanceS)),
    refusedHonestCyclesAfterGlitch: refusedTotal,
    recoveredAfterS,
    reasons,
  };
}

// Probe 2: Penalised honest endpoint skipped on warm fan-out:
// (2a) Cold-start +20s fork while H transiently 503s once at t=0 (or at t=90s), then H recovers 1s later;
//      A glitches to +30s fork (number 22_000_000) within 60s of H's transient 503 (at 3s into slot, where H WOULD have been anchorCurrent!).
async function probePenalisedHonestSkipped({ coldStartFork = 20 }) {
  let forkLead = coldStartFork;
  let hFail = true;
  const w = makeWorld({
    urls: [A, H],
    behaviour: (url, w) => {
      if (url === H && hFail) return { error: "HTTP 503" };
      if (url === A && forkLead !== null) {
        const h = w.honest(0, 0);
        return {
          head: {
            number: forkLead === 30 ? 22_000_000 : h.number + Math.ceil(forkLead / 12),
            timestamp: Math.floor(w.utc) + forkLead,
            tag: `f${forkLead}`,
          },
          dateS: null,
        };
      }
      return { head: w.honest(0, 0), dateS: null };
    },
  });
  await w.cycle(); // cold start: H 503s once, A serves +20s fork (or honest if coldStartFork=null)
  forkLead = null;
  // Next cycle (t=3s): if coldStartFork != null, c0 had staleReason != null so state.compare=true!
  // Suppose H's transient 503 lasted 4s (t=0..4s), so H fails at t=3s too (extending penaltyUntil to t=63s),
  // while A is now honest at t=3s (admitted -> state.compare becomes false!).
  w.advance(3);
  const c1 = await w.cycle(); // A honest (admitted! state.compare=false!), H still 503 -> H penaltyUntil = t+60s = 63s
  hFail = false; // H recovers at t=4s! H is now 100% healthy for the next 59 seconds!
  w.advance(12); // t=15s (3s into block, H is 100% healthy and anchorCurrent!)
  forkLead = 30; // ONE cycle +30s fork on A (block 22_000_000)
  const g = await w.cycle();
  forkLead = null;
  let refused = 0;
  const reasons = {};
  for (let i = 0; i < 40; i++) {
    w.advance(3);
    const r = await w.cycle();
    if (r.stale) {
      refused++;
      reasons[r.stale] = (reasons[r.stale] ?? 0) + 1;
    }
  }
  return {
    coldStartFork,
    c1Admitted: c1.stale === null,
    glitchReqs: g.reqs,
    glitchChosenEp: g.ep,
    glitchBlock: g.n,
    glitchStale: g.stale,
    floorAfterGlitch: w.ev()?.maxNumber ? Number(w.ev().maxNumber) : null,
    refusedNext40HonestCycles: `${refused}/40`,
    reasons,
  };
}

// Probe 1D: Exact repro_d_skew_poison {0,3,6,9} 3s polling grid (coldForkLead=20, zero HTTP errors, accurate PC clock),
// with ONE routine missed 12s Ethereum slot at the glitch cycle (so honest block age is 15s <= 30s maxHeadAgeS).
async function probeMissedSlotExact3sGrid({ glitchForkNumber = null } = {}) {
  let forkLead = 20;
  let missedSlotAt132 = false;
  const w = makeWorld({
    urls: [A, H],
    behaviour: (url, w) => {
      const h = missedSlotAt132 && Math.floor((w.utc - T0) / 12) === 11 ? w.honest(1, 0) : w.honest(0, 0);
      if (url === A && forkLead !== null) {
        return {
          head: {
            number: forkLead === 30 && glitchForkNumber ? glitchForkNumber : (h.number + Math.ceil(forkLead / 12)),
            timestamp: Math.floor(w.utc) + forkLead,
            tag: `f${forkLead}`,
          },
          dateS: null,
        };
      }
      return { head: h, dateS: null };
    },
  });
  await w.cycle();
  forkLead = null;
  for (let i = 0; i < 44; i++) { w.advance(3); await w.cycle(); } // t = 132s
  missedSlotAt132 = true; // validator missed slot at t=132s -> honest head at t=135s is block from t=120s (15s old, 100% fresh)
  w.advance(3); // t = 135s
  forkLead = 30;
  const g = await w.cycle();
  forkLead = null;
  missedSlotAt132 = false;
  w.advance(9); // t = 144s (next block mined at t=144s, back on {0,3,6,9} grid)
  let refused40 = 0, refusedTotal = 0, streak = 0, k = 0;
  const reasons = {};
  for (; k < 9600 && streak < 20; k++) {
    const r = await w.cycle();
    if (k < 40 && r.stale) refused40++;
    if (r.stale) { streak = 0; refusedTotal++; reasons[r.stale] = (reasons[r.stale] ?? 0) + 1; } else streak++;
    w.advance(3);
  }
  return { glitchChosenEp: g.ep, glitchStale: g.stale, floorAfterGlitch: Number(w.ev().maxNumber), anchorLeadAfterGlitchS: Math.round(w.ev().anchorOffsetS), refusedNext40: `${refused40}/40`, refusedTotal, reasons };
}


test("r9c 1A/1B/1C: a cold-start fork then a +30 s one-cycle fork late in the slot never poisons the floor or anchor", async () => {
  for (const args of [
    { coldForkLead: 22, preCycles: 42, stepS: 3, glitchAdvanceS: 3 },
    { coldForkLead: 20, preCycles: 40, stepS: 3, glitchAdvanceS: 11 },
    { coldForkLead: 20, preCycles: 40, stepS: 3, glitchAdvanceS: 11, glitchForkNumber: 22_000_000 },
  ]) {
    const r = await probeSlotEndSkewNullPoison(args);
    // the late-slot +30 s fork never raises the floor or anchor (before: 1,499 / 2,166 / 9,600+ refused, never recovered
    // for the 22M variant). Stated residual: the cold-start fork itself (no Date anywhere, no anchor: indistinguishable
    // from a slow PC clock) still inflates the anchor by its lead, refusing a bounded run of honest cycles STALE_HEAD
    // until it decays (measured 72 cycles / 864 s), never HEAD_REGRESSED and never needing a deadman restart.
    assert.ok(r.floorAfterGlitch < 22_000_000, `${JSON.stringify(args)} floor ${r.floorAfterGlitch}`);
    assert.ok(r.anchorLeadAfterGlitchS <= args.coldForkLead, `${JSON.stringify(args)} anchor lead ${r.anchorLeadAfterGlitchS}`);
    assert.ok(r.refusedHonestCyclesAfterGlitch <= 100, `${JSON.stringify(args)} refused ${r.refusedHonestCyclesAfterGlitch}`);
    assert.deepEqual(Object.keys(r.reasons).filter((k) => k !== "STALE_HEAD"), [], JSON.stringify(r.reasons));
    assert.equal(typeof r.recoveredAfterS, "number");
  }
});

test("r9c 1D/1E: a +30 s fork during a routine missed slot (3 s polling grid) never poisons the floor or anchor", async () => {
  for (const glitchForkNumber of [null, 22_000_000]) {
    const r = await probeMissedSlotExact3sGrid({ glitchForkNumber });
    assert.ok(r.floorAfterGlitch < 22_000_000, `floor ${r.floorAfterGlitch}`);
    assert.equal(r.refusedTotal, 0, JSON.stringify(r.reasons));
  }
});

test("r9c 2A/2B: an honest backup penalised by one transient 503 is still asked when the active head jumps ahead; the fork never wins and never poisons the floor", async () => {
  for (const coldStartFork of [20, null]) {
    const r = await probePenalisedHonestSkipped({ coldStartFork });
    assert.equal(r.glitchReqs, 2, `cold ${coldStartFork}: backup asked`);
    // review r9f: after a cold-start fork pushed the anchor ahead, the glitch cycle may be refused (the wall clock alone
    // no longer demotes the freshest head) instead of served by the backup - either way the fork is not admitted
    assert.ok((r.glitchStale === null && r.glitchBlock < 22_000_000) || r.glitchStale === "FUTURE_BLOCK_TIMESTAMP", JSON.stringify(r));
    assert.ok(r.floorAfterGlitch < 22_000_000, `cold ${coldStartFork}: floor ${r.floorAfterGlitch}`);
    assert.equal(r.refusedNext40HonestCycles, "0/40");
  }
});

// review r9d (independent reviewer): smaller-lead forks after a cold-start fork, and the cold-start rule
async function coldThenGlitch(coldLead, glitchLead, cycles = 300) {
  let lead = coldLead;
  let big = false;
  const w = makeWorld({ urls: [A, H], behaviour: (url, ww) => {
    const h = ww.honest(0, 0);
    if (url === A && lead !== null) return { head: { number: big ? 22_000_000 : h.number + Math.ceil(lead / 12), timestamp: Math.floor(ww.utc) + lead, tag: `f${lead}` }, dateS: null };
    return { head: h, dateS: null };
  } });
  await w.cycle();
  lead = null;
  for (let i = 0; i < 40; i++) { w.advance(3); await w.cycle(); }
  w.advance(11 - ((w.utc - T0) % 12));
  lead = glitchLead; big = true;
  await w.cycle();
  lead = null; big = false;
  let refused = 0;
  const reasons = {};
  for (let i = 0; i < cycles; i++) { w.advance(3); const r = await w.cycle(); if (r.stale) { refused++; reasons[r.stale] = (reasons[r.stale] ?? 0) + 1; } }
  return { floor: Number(w.ev().maxNumber), refused, reasons };
}

test("r9d: cold-start fork then a +16 / +25 / +30 s one-cycle fork numbered 22,000,000 late in the slot never raises the floor; with a second provider answering at cold start no honest cycle is refused (reviewer: +16 / +25 poisoned the floor permanently)", async () => {
  for (const [coldLead, glitchLead] of [[20, 16], [20, 30], [25, 25]]) {
    const r = await coldThenGlitch(coldLead, glitchLead);
    assert.ok(r.floor < 22_000_000, `${coldLead}/${glitchLead}: floor ${r.floor}`);
    assert.equal(r.refused, 0, `${coldLead}/${glitchLead}: ${JSON.stringify(r.reasons)}`);
  }
});
