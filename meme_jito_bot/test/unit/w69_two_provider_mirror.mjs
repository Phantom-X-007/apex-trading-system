/**
 * Test helper (not a test file): one mock `{ call }` chain presented as TWO providers that serve the same bytes, for the
 * enricher tests whose subject is decoding and binding, not the quorum. Each distinct request reaches the mock once, so
 * per-call fixtures (slot counters, call logs) keep their meaning. The quorum itself (disagreement, abstention, slot
 * skew, retry) is tested against the real ReadOnlyRpc in w69_meme_evidence_quorum.test.mjs.
 */
export function mirroredProviders(rpc, { history } = {}) {
  const shared = new Map(); // request -> { promise, left }: the second provider takes the first provider's answer
  return {
    providerCount: 2,
    call: (method, params) => (method === 'getSignaturesForAddress' && history !== undefined ? Promise.resolve(typeof history === 'function' ? history(params) : history) : rpc.call(method, params)),
    callProvider(index, method, params) {
      if (index !== 0 && index !== 1) throw new RangeError('Unknown RPC provider');
      // round 8: the curve's chain history (rows, or (params) => rows), when the test gives one
      if (method === 'getSignaturesForAddress' && history !== undefined) return Promise.resolve(typeof history === 'function' ? history(params) : history);
      const key = JSON.stringify([method, params]);
      let entry = shared.get(key);
      if (!entry) shared.set(key, (entry = { promise: rpc.call(method, params), left: 2 }));
      if (--entry.left === 0) shared.delete(key);
      return entry.promise;
    },
  };
}
