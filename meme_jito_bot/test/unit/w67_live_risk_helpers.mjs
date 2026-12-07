// Test doubles for the W67 live-risk gates (R-145 / R-147). Not a test file itself (no `.test.mjs` suffix).

/**
 * Hand-made records in older suites carry no `decision` stamp; the runner always stamps one. This stamps "decided now"
 * on the runtime's own clock so those suites keep testing what they tested, while the stale gate stays fail closed.
 */
export function stampDecisions(rt, nowFn = () => Date.now()) {
  const onRecords = rt.onRecords.bind(rt);
  rt.onRecords = (records) => onRecords(records.map((r) => (r?.decision ? r : { ...r, decision: { slot: 1, ms: nowFn(), index: 0 } })));
  return rt;
}

/** `getTransaction` JSON-RPC answer (json encoding) for a confirmed tx whose fee payer moved `pre -> post` lamports. */
export function confirmedTxResponse(id, { payer, slot = 1, pre, post, preTokenBalances = [], postTokenBalances = [] }) {
  const meta = { err: null, preBalances: [Number(pre)], postBalances: [Number(post)], preTokenBalances, postTokenBalances };
  return new Response(JSON.stringify({ jsonrpc: '2.0', id, result: { slot, meta, transaction: { message: { accountKeys: [payer] } } } }), { status: 200 });
}

/** Wraps a fake network's fetch so `getTransaction` answers a confirmed tx per `deltaFor(signature)` (default: zero delta). */
export function withConfirmedTx(fetchImpl, payer, deltaFor = () => ({ pre: 0, post: 0 })) {
  return async (url, init) => {
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : null;
    if (body?.method !== 'getTransaction') return fetchImpl(url, init);
    const d = deltaFor(body.params[0]);
    return d ? confirmedTxResponse(body.id, { payer, ...d }) : new Response(JSON.stringify({ jsonrpc: '2.0', id: body.id, result: null }), { status: 200 });
  };
}

/**
 * W69 round 4: `net.land(sig)` records the landing at `state.slot + 1` without moving the chain tip, so a confirmed read
 * right after it carries a context slot BELOW the landed slot (a lagging RPC), which the executor now ignores. A healthy
 * chain has reached the landing by the time it reports it: land, then advance the tip to the landed slot.
 */
export function landAndAdvance(net, sig, opts) {
  net.land(sig, opts);
  net.state.slot = BigInt(net.signatureStatuses.get(sig).slot);
}
