/**
 * APEX W69 (Lane B) — Compound v3 discovery: one Comet index file loaded OFF the keeper's main thread (#847 round 2,
 * Codex blocker 4). READ-ONLY: reads one local file, no RPC, no key, no signing (LIVE_BROADCAST_CAPABLE = false).
 *
 * The keeper's event loop also runs the existing execution call; a 100,000-account index is ~35 MB of JSON whose
 * synchronous read + parse + strict validation took ~85 ms in one turn. compound_v3_borrower_scan.mjs therefore hands a
 * large file to this module in a worker thread: the shared loader (loadBorrowerIndex: symlink refusal, size cap, strict
 * schema parse, INDEX_* codes) runs here, and only a compact, clone-cheap entry crosses back (the borrower list as ONE
 * string of 40-hex words, decimal block strings, the anchor and the reconciling flag). A failure crosses back as its
 * closed-list code only (never a message).
 */
import { isMainThread, parentPort, workerData } from "node:worker_threads";

import { loadBorrowerIndex } from "../evm_hidden_edges_bot/morpho_borrower_indexer.mjs";

export const LIVE_BROADCAST_CAPABLE = false;
export const WORKER_TAG = "apex.keepers_evm.compound_v3_index_worker.v1";

/**
 * A loaded index (loadBorrowerIndex) -> the scan's entry for `marketId` (the Comet's ALL_ACCOUNTS_MARKET):
 * { startBlock, cursor, anchorBlock (decimal strings or null), anchorHash (or null), reconciling, words } where `words`
 * is the sorted borrower addresses without "0x", concatenated (40 hex characters each).
 */
export function cometIndexEntry(index, marketId) {
  const m = index.markets.get(marketId) ?? null;
  if (!m) return { startBlock: null, cursor: null, anchorBlock: null, anchorHash: null, reconciling: false, words: "" };
  return {
    startBlock: m.startBlock.toString(),
    cursor: m.lastIndexedBlock === null ? null : m.lastIndexedBlock.toString(),
    anchorBlock: m.anchor ? m.anchor.block.toString() : null,
    anchorHash: m.anchor ? m.anchor.hash : null,
    reconciling: m.reconciling === true,
    words: [...m.borrowers.keys()].sort().map((a) => a.slice(2)).join(""),
  };
}

if (!isMainThread && workerData?.tag === WORKER_TAG) {
  const { file, chainId, comet, marketId } = workerData;
  try {
    parentPort.postMessage({ ok: true, entry: cometIndexEntry(loadBorrowerIndex(file, { chainId, morpho: comet }), marketId) });
  } catch (e) {
    parentPort.postMessage({ ok: false, code: typeof e?.code === "string" ? e.code : "INDEX_ERROR" });
  }
}
