// Test-only helper (not a test file): a head-liveness tracker that has already seen the previous block one block
// interval earlier on its own fake monotonic clock, so the head a test serves next is an in-step ADVANCE.
import { createHeadLiveness } from "../../rpc_safety.mjs";

export function warmedHeadLiveness({ number, timestampS, pcNowMs, stepS = 12n }) {
  let mono = 1_000;
  const tracker = createHeadLiveness({ monoMs: () => mono });
  try {
    tracker.admit({ number: number - 1n, timestampS: timestampS - stepS }, { pcNowMs: pcNowMs - Number(stepS) * 1_000, maxAgeMs: 30_000n });
  } catch (e) {
    if (e.code !== "HEAD_LIVENESS_UNPROVEN") throw e;
  }
  mono += Number(stepS) * 1_000;
  return Object.assign(tracker, { advanceMono: (ms) => { mono += ms; } });
}
