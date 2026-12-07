/**
 * W68 follow-up to PR #731 (head-trust liveness residuals; docs/pending/keepers_head_plausibility.md). A head ONLY the
 * wall clock refused (the slow-clock attestation) is provisional evidence: it refuses exactly as before, a confirmed head
 * on its chain promotes it, and a supported head it cannot share a chain with (or, on its chain, one a current Date dates
 * current) drops it. Pure node:test on in-process fixtures (head_plausibility_grid.mjs): no network, no keys, no real
 * time. Nothing is armed.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import * as R from "../../evm_rpc.mjs";
import { GRID, runGrid, runScenario } from "./head_plausibility_grid.mjs";

// ---------------------------------------------------------------------------------------------------------------------
// headsOnOneChain: the chain's own number/timestamp relation, never this PC's clocks
// ---------------------------------------------------------------------------------------------------------------------
test("headsOnOneChain: honest pairs (missed slots, 2 s and 250 ms chains with whole-second timestamps) are one chain; jump-numbered, backwards and same-number-other-time heads are not", () => {
  const h = (number, timestamp) => ({ number: BigInt(number), timestamp });
  // Ethereum: 12 s slots, a missed slot only widens the gap
  assert.equal(R.headsOnOneChain(h(22_000_000, 1_000), h(22_000_001, 1_012), 12), true);
  assert.equal(R.headsOnOneChain(h(22_000_000, 1_000), h(22_000_001, 1_048), 12), true, "three missed slots");
  assert.equal(R.headsOnOneChain(h(22_000_001, 1_048), h(22_000_000, 1_000), 12), true, "order does not matter");
  // a fork shifted ahead in time AND number (consistent) cannot be told apart from the chain by numbers alone
  assert.equal(R.headsOnOneChain(h(22_000_002, 1_020), h(22_000_000, 1_000), 12), true);
  // jump-numbered forks: far more blocks than their timestamps allow
  assert.equal(R.headsOnOneChain(h(22_000_000, 1_020), h(21_000_000, 1_000), 12), false, "the 22M fork vs an honest 21M head");
  assert.equal(R.headsOnOneChain(h(23_000_000, 1_000 + 86_400), h(22_000_000, 1_000), 12), false, "+1M numbers, +1 day");
  assert.equal(R.headsOnOneChain(h(22_000_010, 1_020), h(22_000_000, 1_000), 12), false, "10 blocks in 20 s on a 12 s chain");
  // a low-numbered fork with a current timestamp
  assert.equal(R.headsOnOneChain(h(21_999_700, 1_000), h(22_000_000, 995), 12), false);
  // one number, one time (a reorg sibling keeps its slot)
  assert.equal(R.headsOnOneChain(h(22_000_000, 1_000), h(22_000_000, 1_001), 12), true);
  assert.equal(R.headsOnOneChain(h(22_000_000, 1_000), h(22_000_000, 1_030), 12), false);
  // Base: exactly 2 s
  assert.equal(R.headsOnOneChain(h(30_000_000, 1_000), h(30_000_015, 1_030), 2), true);
  assert.equal(R.headsOnOneChain(h(30_000_000, 1_000), h(30_000_030, 1_030), 2), false);
  // a 250 ms chain with whole-second timestamps: 4 blocks share a second
  assert.equal(R.headsOnOneChain(h(400_000_000, 1_000), h(400_000_043, 1_010), 0.25), true);
  assert.equal(R.headsOnOneChain(h(400_000_000, 1_000), h(400_000_003, 1_000), 0.25), true, "4 blocks share one whole second");
  assert.equal(R.headsOnOneChain(h(400_000_000, 1_000), h(400_000_200, 1_010), 0.25), false);
  // no bound: nothing is judged (unknown chains keep the evidence exactly as before)
  assert.equal(R.headsOnOneChain(h(23_000_000, 1_000), h(22_000_000, 1_000), null), true);
  assert.equal(R.CHAIN_MIN_BLOCK_TIME_S.get(1n), 12);
  assert.equal(R.CHAIN_MIN_BLOCK_TIME_S.get(8453n), 2);
  assert.equal(R.CHAIN_MIN_BLOCK_TIME_S.has(42161n), false, "Arbitrum never attests a scan batch: no evidence to judge");
  assert.throws(() => R.makeFailoverEvmRpc(["https://a.example.invalid"], { expectedChainId: 1, minBlockTimeS: 0 }), /minBlockTimeS/);
});

// ---------------------------------------------------------------------------------------------------------------------
// Residual grid cases ported from the sweep: each was refused anchor-only (HEAD_ANCHOR_BLOCKED, deadman restart) at
// e45980b2 on an honest chain, or (R1) admitted a +20 s fork at cold start and then wedged HEAD_REGRESSED for good.
// ---------------------------------------------------------------------------------------------------------------------
const RESIDUALS = [
  // R1: PC clock 8 s ahead, a fork numbered +1,000,000 (the "22M" fork) 20 s ahead at cold start next to an honest host
  // with a Date: the wall clock alone read it +12 s (inside FUTURE_SKEW_S); a distinct provider's current Date puts it
  // +20 s ahead. Before: admitted, then 59 honest cycles HEAD_REGRESSED.
  ["R1 +8 s PC clock, 22M-style fork vs a Date-sending host", { chain: "eth", skewS: 8, gapSlots: 1, topology: "2-hdate", event: { kind: "coldFork", leadS: 20, jump: true } }],
  ["R1 +8 s PC clock, 22M-style fork, both hosts send Date", { chain: "eth", skewS: 8, gapSlots: 1, topology: "2-date", event: { kind: "coldFork", leadS: 20, jump: true } }],
  // R2: a 36 s run of missed slots with this PC 16 s slow: a cold-start fork's provisional anchor called 12-24 s old
  // honest heads stale; another host's current Date dates them current (before: 7 anchor-only refusals)
  ["R2 missed slots, PC 16 s slow, Date on the other host", { chain: "eth", skewS: -16, gapSlots: 3, topology: "2-hdate", event: { kind: "coldFork", leadS: 20, jump: false } }],
  // R3: a cold-start fork without a Date, then the honest endpoint's own current Date: its provisional floor (+3 blocks)
  // no longer refuses the honest chain HEAD_REGRESSED (Ethereum, Base 2 s, a 250 ms chain)
  ["R3 cold no-Date fork, Ethereum", { chain: "eth", skewS: 0, gapSlots: 2, topology: "1-date", event: { kind: "coldFork", leadS: 30, jump: false } }],
  ["R3 cold no-Date fork, Base 2 s", { chain: "base", skewS: 0, gapSlots: 1, topology: "1-date", event: { kind: "coldFork", leadS: 20, jump: false } }],
  ["R3 cold no-Date fork, 250 ms chain", { chain: "fast", skewS: 0, gapSlots: 1, topology: "1-date", event: { kind: "coldFork", leadS: 30, jump: false } }],
];

for (const [name, scenario] of RESIDUALS) {
  test(`residual ${name}: no honest head is refused anchor-only and nothing bad is admitted`, async () => {
    const r = await runScenario(scenario);
    assert.equal(r.admittedBad, 0, r.safetyWhy ?? "");
    assert.equal(r.anchorBlockedFresh, 0, r.livenessWhy ?? "");
    assert.equal(r.liveness, false);
  });
}

test("stated residual: two Date-less hosts and a far-future +1,000,000 cold-start head - the floor no longer wedges HEAD_REGRESSED (the second host proves the head is not on the chain); its anchor still refuses until the deadman restart (no clock independent of this PC to re-anchor on)", async () => {
  const r = await runScenario({ chain: "eth", skewS: 0, gapSlots: 1, topology: "2-nodate", event: { kind: "bogusFar" } });
  assert.equal(r.admittedBad, 0);
  assert.match(r.livenessWhy ?? "", /^STALE_HEAD/, "never HEAD_REGRESSED any more");
});

// ---------------------------------------------------------------------------------------------------------------------
// Safety guards: what a supported head must never outvote
// ---------------------------------------------------------------------------------------------------------------------
test("guards: a low-numbered fork with a current Date right after an honest cold start, every host lagging alike, a stuck or lagging endpoint - never admitted, at any PC clock skew", async () => {
  const events = [
    { kind: "lowFork", from: "cold1", lagS: 20 },
    { kind: "lowFork", from: "cold1" },
    { kind: "lowFork", from: "mid" },
    { kind: "allLag", lagS: 40 },
    { kind: "stuckMid" },
    { kind: "lagging", lagS: 40 },
  ];
  for (const skewS of [-30, -20, -16, -8, 0, 8, 16, 30]) for (const topology of ["1-date", "2-nodate", "2-hdate", "2-date"]) for (const event of events) {
    const r = await runScenario({ chain: "eth", skewS, gapSlots: 1, topology, event });
    // e45980b2 admitted none of these except a lagging endpoint's first cold-start cycles in two corners (the wall
    // clock alone at a cold start: unchanged); the grid test below pins the exact before/after sets
    if (!(event.kind === "lagging" && skewS === -30)) assert.equal(r.admittedBad, 0, `${skewS} ${topology} ${JSON.stringify(event)}: ${r.safetyWhy}`);
  }
});

// ---------------------------------------------------------------------------------------------------------------------
// The grid: no cycle admitted that e45980b2 refused (fixture), fewer honest chains refused anchor-only
// ---------------------------------------------------------------------------------------------------------------------
/** liveness-only scenarios of the test grid after this change (measured; see the design note) */
const LIVENESS_ONLY_AFTER = 234;

const BEFORE = JSON.parse(fs.readFileSync(new URL("./fixtures/head_grid_before_e45980b2.json", import.meta.url), "utf8"));
const unrange = (s) => new Set((s ? s.split(",") : []).flatMap((part) => {
  const [a, b] = part.split("-").map(Number);
  return b === undefined ? [a] : Array.from({ length: b - a + 1 }, (_, i) => a + i);
}));

test("grid (chains x skews -30..+30 x gaps 1/3 x topologies x events): zero new admitted stale / forked / bogus / lagging cycles vs e45980b2; liveness-only cases cut", async () => {
  const r = await runGrid({ ...GRID, ...BEFORE.grid }, { keep: 0 });
  assert.equal(r.total, BEFORE.total);
  const newer = [];
  for (const [list, before] of [[r.signatures, BEFORE.admittedBad], [r.lagSignatures, BEFORE.admittedLagging]]) {
    list.forEach((sig, i) => {
      const was = unrange(before[i]);
      for (const c of unrange(sig ? sig.split(",").map(Number).join(",") : "")) if (!was.has(c)) newer.push(`${i}:${c}`);
    });
  }
  assert.deepEqual(newer, [], "a cycle admitted that e45980b2 refused");
  assert.ok(r.safety_failures <= BEFORE.safety_failures, `${r.safety_failures} > ${BEFORE.safety_failures}`);
  // before: 307 of 3,360 liveness-only (e45980b2); pinned so a regression is visible
  assert.ok(r.liveness_only <= LIVENESS_ONLY_AFTER, `liveness_only ${r.liveness_only} (before ${BEFORE.liveness_only})`);
  assert.ok(r.liveness_only < BEFORE.liveness_only);
});
