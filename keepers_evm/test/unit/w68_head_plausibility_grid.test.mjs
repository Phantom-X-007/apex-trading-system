/**
 * W68 follow-up to PR #731 (head-trust liveness residuals; docs/pending/keepers_head_plausibility.md). A head ONLY the
 * wall clock refused (the slow-clock attestation) is provisional evidence: it refuses exactly as before, a confirmed head
 * on its chain promotes it, and it is never removed: a scan whose own corroboration shows it is not on the scanned chain
 * (a distinct provider), or ahead of real time (two distinct providers' Dates), is exempt from it for that scan only.
 * Review r2 (fdffe8d8): an HTTP Date may only refuse more than e45980b2, or help a head together with an independent
 * provider. Pure node:test on in-process fixtures (head_plausibility_grid.mjs): no network, no keys, no real time.
 * Nothing is armed.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";

import * as R from "../../evm_rpc.mjs";
import { ADV_GRID, GRID, advGridScenarios, runGrid, runScenario } from "./head_plausibility_grid.mjs";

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
  // review r2 nit: a higher block never carries an earlier timestamp (consensus: child >= parent), not even by 1 s
  assert.equal(R.headsOnOneChain(h(22_000_001, 999), h(22_000_000, 1_000), 12), false);
  assert.equal(R.headsOnOneChain(h(400_000_001, 1_000), h(400_000_000, 1_000), 0.25), true, "equal whole seconds stay one chain");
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
  // review r2 nit: a bound above the table's for a listed chain is refused (it would call honest heads of one chain two
  // chains); a smaller one (or any bound on an unlisted chain) is accepted
  assert.throws(() => R.makeFailoverEvmRpc(["https://a.example.invalid"], { expectedChainId: 8453, minBlockTimeS: 12 }), /exceeds chain 8453's 2 s bound/);
  assert.throws(() => R.makeFailoverEvmRpc(["https://a.example.invalid"], { expectedChainId: 1, minBlockTimeS: 13 }), /exceeds/);
  assert.doesNotThrow(() => R.makeFailoverEvmRpc(["https://a.example.invalid"], { expectedChainId: 8453, minBlockTimeS: 1 }));
  assert.doesNotThrow(() => R.makeFailoverEvmRpc(["https://a.example.invalid"], { expectedChainId: 990_001, minBlockTimeS: 60 }));
});

// ---------------------------------------------------------------------------------------------------------------------
// Residual grid cases ported from the sweep: each was refused anchor-only (HEAD_ANCHOR_BLOCKED, deadman restart) at
// e45980b2 on an honest chain, or (R1) admitted a +20 s fork at cold start and then wedged HEAD_REGRESSED for good.
// ---------------------------------------------------------------------------------------------------------------------
const RESIDUALS = [
  // R1: PC clock 8 s ahead, a fork numbered +1,000,000 (the "22M" fork) 20 s ahead at cold start next to an honest host
  // with a Date: the wall clock alone read it +12 s (inside FUTURE_SKEW_S); a distinct provider's sound current Date
  // puts it +20 s ahead (refused, never chosen over anything: review r2). Before: admitted, then 59 honest cycles
  // HEAD_REGRESSED.
  ["R1 +8 s PC clock, 22M-style fork vs a Date-sending host", { chain: "eth", skewS: 8, gapSlots: 1, topology: "2-hdate", event: { kind: "coldFork", leadS: 20, jump: true } }],
  ["R1 +8 s PC clock, 22M-style fork, both hosts send Date", { chain: "eth", skewS: 8, gapSlots: 1, topology: "2-date", event: { kind: "coldFork", leadS: 20, jump: true } }],
];

for (const [name, scenario] of RESIDUALS) {
  test(`residual ${name}: no honest head is refused anchor-only and nothing bad is admitted`, async () => {
    const r = await runScenario(scenario);
    assert.equal(r.admittedBad, 0, r.safetyWhy ?? "");
    assert.equal(r.anchorBlockedFresh, 0, r.livenessWhy ?? "");
    assert.equal(r.liveness, false);
  });
}

// Review r2 (fdffe8d8): R2 / R3 were won with ONE uncorroborated Date (another host's in R2, the head's own in R3). A
// single endpoint's Date cannot be told from a forged slow one (2A / 2B: stale heads admitted), so these gains are
// dropped: the anchor-only refusals are back to exactly e45980b2's count (deadman restart), and nothing bad is admitted.
// With a Date on BOTH hosts the same events never refuse an honest head (corroborated real time).
const DROPPED = [
  ["R2 missed slots, PC 16 s slow, Date on the other host only", { chain: "eth", skewS: -16, gapSlots: 3, topology: "2-hdate", event: { kind: "coldFork", leadS: 20, jump: false } }, 7],
  ["R3 cold no-Date fork, Ethereum, one Date-sending endpoint", { chain: "eth", skewS: 0, gapSlots: 2, topology: "1-date", event: { kind: "coldFork", leadS: 30, jump: false } }, 3],
  ["R3 cold no-Date fork, Base 2 s, one Date-sending endpoint", { chain: "base", skewS: 0, gapSlots: 1, topology: "1-date", event: { kind: "coldFork", leadS: 20, jump: false } }, 15],
  ["R3 cold no-Date fork, 250 ms chain, one Date-sending endpoint", { chain: "fast", skewS: 0, gapSlots: 1, topology: "1-date", event: { kind: "coldFork", leadS: 30, jump: false } }, 29],
];

for (const [name, scenario, beforeRefused] of DROPPED) {
  test(`dropped gain ${name}: e45980b2's refusals exactly (one Date is never enough), nothing bad admitted; two Dates clear it`, async () => {
    const r = await runScenario(scenario);
    assert.equal(r.admittedBad, 0, r.safetyWhy ?? "");
    assert.equal(r.anchorBlockedFresh, beforeRefused, r.livenessWhy ?? "");
    const both = await runScenario({ ...scenario, topology: "2-date" });
    assert.equal(both.admittedBad, 0, both.safetyWhy ?? "");
    assert.equal(both.anchorBlockedFresh, 0, both.livenessWhy ?? "");
  });
}

test("stated residual: two Date-less hosts and a far-future +1,000,000 cold-start head - the floor no longer wedges HEAD_REGRESSED (the second host shows each scan's head is not on its chain); its anchor still refuses until the deadman restart (no corroborated clock to judge it by)", async () => {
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
const LIVENESS_ONLY_AFTER = 304;
/** scenarios with ANY anchor-only refusal of a fresh honest head after this change (measured) */
const LIVENESS_ANY_AFTER = 778;

const BEFORE = JSON.parse(fs.readFileSync(new URL("./fixtures/head_grid_before_e45980b2.json", import.meta.url), "utf8"));
// e45980b2's admitted bad / lagging cycles on a subset of the adversarial-Date grid (review r2; same generator: the
// grid harness run against e45980b2's evm_rpc.mjs, cycles range-encoded per scenario index)
const ADV_BEFORE = JSON.parse(fs.readFileSync(new URL("./fixtures/head_grid_adv_before_e45980b2.json", import.meta.url), "utf8"));
const unrange = (s) => new Set((s ? s.split(",") : []).flatMap((part) => {
  const [a, b] = part.split("-").map(Number);
  return b === undefined ? [a] : Array.from({ length: b - a + 1 }, (_, i) => a + i);
}));
/** cycles admitted now that the reference refused: "scenarioIndex:cycle" */
const newlyAdmitted = (r, before) => {
  const newer = [];
  for (const [list, ref] of [[r.signatures, before.admittedBad], [r.lagSignatures, before.admittedLagging]]) {
    list.forEach((sig, i) => {
      const was = unrange(ref[i]);
      for (const c of unrange(sig)) if (!was.has(c)) newer.push(`${i}:${c}`);
    });
  }
  return newer;
};

test("grid (chains x skews -30..+30 x gaps 1/3 x topologies x events): zero new admitted stale / forked / bogus / lagging cycles vs e45980b2; fewer safety failures and fewer honest chains refused anchor-only", async () => {
  const r = await runGrid({ ...GRID, ...BEFORE.grid }, { keep: 0 });
  assert.equal(r.total, BEFORE.total);
  assert.deepEqual(newlyAdmitted(r, BEFORE), [], "a cycle admitted that e45980b2 refused");
  assert.ok(r.safety_failures < BEFORE.safety_failures, `${r.safety_failures} >= ${BEFORE.safety_failures}`);
  // before: 307 liveness-only / 802 any of 3,360 (e45980b2); pinned so a regression is visible
  assert.ok(r.liveness_only <= LIVENESS_ONLY_AFTER, `liveness_only ${r.liveness_only} (before ${BEFORE.liveness_only})`);
  assert.ok(r.liveness_any <= LIVENESS_ANY_AFTER && r.liveness_any < BEFORE.liveness_any, `liveness_any ${r.liveness_any} (before ${BEFORE.liveness_any})`);
});

test("adversarial Date grid (review r2): a hostile SECONDARY or BACKUP serving honest / regressed / low-fork / stale heads with a slow, forged-old, forged-new, ts-15, ts or wall-clock Date - zero cycles admitted that e45980b2 refused", async () => {
  const r = await runGrid({ ...ADV_GRID, ...ADV_BEFORE.grid }, { keep: 0, scenarios: advGridScenarios });
  assert.equal(r.total, ADV_BEFORE.total);
  assert.deepEqual(newlyAdmitted(r, ADV_BEFORE), [], "a cycle admitted that e45980b2 refused");
  assert.ok(r.safety_failures <= ADV_BEFORE.safety_failures, `${r.safety_failures} > ${ADV_BEFORE.safety_failures}`);
  // before: 448 of 1,920 with an anchor-only refusal of a fresh honest head (e45980b2); 403 after (measured, pinned)
  assert.ok(r.liveness_any <= 403 && r.liveness_any <= ADV_BEFORE.liveness_any, `liveness_any ${r.liveness_any} (before ${ADV_BEFORE.liveness_any})`);
});
