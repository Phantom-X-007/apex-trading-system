import { b58, solanaBlockAnswer } from '../../../tests/node/live_input_attack_sim_solana.mjs';

/**
 * Test helper (not a test file): one mock `{ call }` chain presented as TWO providers that serve the same bytes, for the
 * enricher tests whose subject is decoding and binding, not the quorum. Each distinct request reaches the mock once, so
 * per-call fixtures (slot counters, call logs) keep their meaning. The quorum itself (disagreement, abstention, slot
 * skew, retry) is tested against the real ReadOnlyRpc in w69_meme_evidence_quorum.test.mjs.
 */
/**
 * Round 11: a ledger `(slot) => txs` (tests/node/live_input_attack_sim_solana.mjs) from chain rows { signature, slot,
 * err, curve, readOnly?, writes? }: each row is one transaction of a payer that holds `curve` writable (read-only when
 * `readOnly`) plus `writes` (more writable keys). Slots in `skipped` were skipped; every other slot was produced.
 */
export const PAYER = b58(Buffer.alloc(32, 7));
export const rowLedger = (rowsOf, skipped = new Set()) => (slot) => (skipped.has(slot) ? null : (rowsOf() ?? []).filter((r) => r.slot === slot).map((r) => ({
  signature: r.signature, err: r.err ?? null,
  accounts: [{ pubkey: PAYER, writable: true, signer: true }, { pubkey: r.curve, writable: !r.readOnly }, ...(r.writes ?? []).map((pubkey) => ({ pubkey, writable: true }))],
})));

export function mirroredProviders(rpc, { history } = {}) {
  const shared = new Map(); // request -> { promise, left }: the second provider takes the first provider's answer
  // round 11: the chain's blocks (getBlocks / getBlock, every slot confirmed) from `history` rows (or () => rows)
  const isBlock = (method) => (method === 'getBlocks' || method === 'getBlock') && history !== undefined;
  const blocks = (method, params) => {
    try {
      return Promise.resolve(solanaBlockAnswer(method, params, { ledger: rowLedger(() => (typeof history === 'function' ? history() : history)), confirmed: Number.MAX_SAFE_INTEGER }));
    } catch (error) {
      return Promise.reject(Object.assign(new Error(error.message), { rpcCode: error.code }));
    }
  };
  return {
    providerCount: 2,
    call: (method, params) => (isBlock(method) ? blocks(method, params) : rpc.call(method, params)),
    callProvider(index, method, params) {
      if (index !== 0 && index !== 1) throw new RangeError('Unknown RPC provider');
      if (isBlock(method)) return blocks(method, params);
      const key = JSON.stringify([method, params]);
      let entry = shared.get(key);
      if (!entry) shared.set(key, (entry = { promise: rpc.call(method, params), left: 2 }));
      if (--entry.left === 0) shared.delete(key);
      return entry.promise;
    },
  };
}
