// Test-only helper (not a test file): a REAL head-liveness tracker fed, on every read, with one independent-publisher
// witness, as a live Pyth Hermes stream hands it over: a publish time equal to the PC time of that read (the tests that
// use this run on a correct PC clock), received just now. Since round 3 that witness is the only way a head is admitted;
// tests that are not about head liveness use this so a healthy head passes. `advanceMono(ms)` moves the monotonic clock.
import { createHeadLiveness } from "../../rpc_safety.mjs";

export function witnessedHeadLiveness() {
  let mono = 1_000;
  const tracker = createHeadLiveness({ monoMs: () => mono });
  return {
    admit: (head, o) => tracker.admit(head, {
      ...o,
      witnesses: [...(o.witnesses ?? []), { timeS: BigInt(Math.floor(Number(o.pcNowMs) / 1_000)), heldMs: 0n }],
    }),
    advanceMono: (ms) => { mono += ms; },
  };
}
