/**
 * M8 listing-notice consumer on the receipt clock (Wave 62 B15, LB9).
 *
 * Reads rows written by `apex/meme_desk/listing_recorder.py` (`data/notices/listings_m8.jsonl`): verifies the
 * schema, the sequence and the SHA-256 hash chain exactly as the Python recorder does (same canonical JSON), and
 * turns an admissible notice into the `view.listing` observation that `planStrategies` M8 already consumes.
 *
 * Clock rule (GROUND_TRUTH §0.2): the venue's `published_ms` (exchange clock) and the recorder's `received_ms`
 * (receipt clock) are never compared for a decision. The listing observation is stamped with `received_ms` as its
 * source and receipt watermark, so the M8 5 s window and `receiptToActMs` are same-clock. `published_ms` rides
 * along as a label only and appears in `m8LatencySplit`, where the cross-clock figure is named as such.
 * Both the recorder and the runner must read the same host clock (one machine) for receipt-to-act to be honest.
 *
 * Refused for acting: backlog rows (first poll after a start: receipt says nothing about age), non-listing kinds,
 * rows after a recorder outage (poll gap), receipts after the decision, receipts older than the M8 window.
 * No network, no keys, no signing: `LIVE_BROADCAST_CAPABLE = false`.
 */
import { createHash } from 'node:crypto';

import { counter, identity, parseFeedJson, stamp } from './meme_rpc_jito.mjs';

export const RECORDER_SCHEMA = 'apex.meme_desk.listing_recorder.v1';
export const LIVE_BROADCAST_CAPABLE = false;
export const GENESIS = '0'.repeat(64);
export const M8_WINDOW_MS = 5_000; // same window as planStrategies / copy_grad_rot.plan_listing
export const M8_MAX_POLL_GAP_MS = 60_000;
const LISTING_KINDS = new Set(['listing_spot', 'listing_perp']);
const ROW_KEYS = [
  'assets', 'backlog', 'body_sha256', 'exchange', 'kind', 'notice_id', 'prev_poll_received_ms', 'prev_row_sha256',
  'published_ms', 'received_ms', 'request_sent_ms', 'row_sha256', 'schema', 'seq', 'source', 'title', 'url',
];

/** Python `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)` for recorder rows. */
export function canonicalRow(value) {
  if (Array.isArray(value)) return '[' + value.map(canonicalRow).join(',') + ']';
  if (value && typeof value === 'object') {
    return '{' + Object.keys(value).sort().map((key) => JSON.stringify(key) + ':' + canonicalRow(value[key])).join(',') + '}';
  }
  if (typeof value === 'number' && !Number.isSafeInteger(value)) throw new Error('Non-integer recorder number');
  return JSON.stringify(value);
}

export function rowSha256(row) {
  const { row_sha256: _ignored, ...body } = row;
  return createHash('sha256').update(canonicalRow(body), 'utf8').digest('hex');
}

const intOrNull = (value, label) => (value === null ? null : counter(value, label));

function validateRow(row, prevHash, prevSeq) {
  if (!row || typeof row !== 'object' || Array.isArray(row) ||
      Object.keys(row).sort().join(',') !== ROW_KEYS.join(',') || row.schema !== RECORDER_SCHEMA) {
    throw new Error('Listing row has the wrong schema or keys');
  }
  if (row.seq !== prevSeq + 1 || row.prev_row_sha256 !== prevHash || row.row_sha256 !== rowSha256(row)) {
    throw new Error('Listing row hash chain or sequence broken');
  }
  for (const key of ['source', 'exchange', 'notice_id', 'title', 'kind', 'url']) {
    if (typeof row[key] !== 'string') throw new Error('Invalid listing row ' + key);
  }
  if (!Array.isArray(row.assets) || row.assets.some((asset) => typeof asset !== 'string') || typeof row.backlog !== 'boolean') {
    throw new Error('Invalid listing row assets or backlog');
  }
  const received = counter(row.received_ms, 'listing received_ms');
  const sent = counter(row.request_sent_ms, 'listing request_sent_ms');
  const prevPoll = intOrNull(row.prev_poll_received_ms, 'listing prev_poll_received_ms');
  intOrNull(row.published_ms, 'listing published_ms');
  if (sent > received || (prevPoll !== null && prevPoll > received) || row.backlog !== (prevPoll === null)) {
    throw new Error('Listing row receipt clock is inconsistent');
  }
}

/**
 * Complete, chain-verified rows from `text` starting at byte `startOffset`. A trailing partial line (recorder
 * mid-append) is left unread; resume with `nextOffset`, `lastHash` and `lastSeq`.
 */
export function readListingRows(text, { startOffset = 0, lastHash = GENESIS, lastSeq = 0 } = {}) {
  const data = Buffer.isBuffer(text) ? text : Buffer.from(text, 'utf8');
  const rows = [];
  let offset = counter(startOffset, 'listing offset');
  let hash = lastHash;
  let seq = lastSeq;
  if (offset > data.length) throw new Error('Listing file truncated before the cursor');
  for (let newline = data.indexOf(10, offset); newline >= 0; newline = data.indexOf(10, offset)) {
    const raw = data.subarray(offset, newline).toString('utf8');
    if (raw.trim()) {
      const row = parseFeedJson(raw);
      validateRow(row, hash, seq);
      rows.push(row);
      hash = row.row_sha256;
      seq = row.seq;
    }
    offset = newline + 1;
  }
  return { rows, nextOffset: offset, lastHash: hash, lastSeq: seq };
}

/** Receipt-clock admission for M8: same-clock age only, never `published_ms`. */
export function m8Admission(row, decision, { windowMs = M8_WINDOW_MS, maxPollGapMs = M8_MAX_POLL_GAP_MS } = {}) {
  const now = stamp(decision);
  const received = counter(row.received_ms, 'listing received_ms');
  const receiptToActMs = now.ms - received;
  const refuse = (reason) => ({ ok: false, reason, receiptToActMs });
  if (!LISTING_KINDS.has(row.kind)) return refuse('not_listing');
  if (row.backlog !== false || row.prev_poll_received_ms === null) return refuse('backlog');
  if (received - counter(row.prev_poll_received_ms, 'listing prev_poll_received_ms') > maxPollGapMs) return refuse('poll_gap');
  if (receiptToActMs < 0) return refuse('future_receipt');
  if (receiptToActMs > windowMs) return refuse('stale_receipt');
  return { ok: true, reason: null, receiptToActMs };
}

/**
 * `view.listing` for `planStrategies` M8, stamped on the receipt clock (`at` = `seen` = `received_ms`, slot of the
 * decision frame that first carried it). `openingMs` (trading open) comes from the caller: the recorder does not parse it.
 */
export function listingObservation(row, { asset, openingMs, decision, ...options }) {
  const admission = m8Admission(row, decision, options);
  if (!admission.ok) return { listing: null, ...admission };
  if (!row.assets.includes(identity(asset, 'listing asset'))) return { listing: null, ok: false, reason: 'asset_mismatch', receiptToActMs: admission.receiptToActMs };
  const now = stamp(decision);
  const at = { slot: now.slot, ms: row.received_ms, index: 0 };
  return {
    ...admission,
    listing: {
      kind: 'listing', ref: 'm8:' + row.row_sha256.slice(0, 32), at, seen: at, exchange: row.exchange, official: true,
      asset, openingMs: counter(openingMs, 'listing opening timestamp'), noticeKey: row.exchange + ':' + row.notice_id,
      publishedMs: row.published_ms, // exchange clock: a label, never a decision input
    },
  };
}

/** Same split as Python `UnifiedFlowCalendar.latency_to_act` (receipt-to-act same clock; the rest cross-clock). */
export function m8LatencySplit(row, actedMs) {
  if (row.published_ms === null) throw new Error('A notice without a publication stamp has no latency split');
  const acted = counter(actedMs, 'acted_ms');
  if (acted < row.received_ms) throw new Error('acted_ms must be at or after the notice was received');
  return {
    entry_id: row.exchange + ':' + row.notice_id,
    published_ms: row.published_ms,
    received_ms: row.received_ms,
    acted_ms: acted,
    published_to_receipt_ms: row.received_ms - row.published_ms,
    receipt_to_act_ms: acted - row.received_ms,
    published_to_act_ms: acted - row.published_ms,
    measurable: true,
  };
}
