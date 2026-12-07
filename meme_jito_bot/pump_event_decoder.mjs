/**
 * W69 — pump.fun program event decoder (pure: no I/O, no keys, no network). Lane B (`meme_jito_bot/`).
 *
 * Program: pump.fun bonding curve, `6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P` (mainnet).
 * Layout source: the program's public Anchor IDL, `idl/pump.json` in github.com/pump-fun/pump-public-docs at commit
 * e244b35ba70864c029411e81ed1bbd4dee4d2926 (2026-11-27, "pump IDL refreshed"), IDL metadata `pump` 0.1.0 (spec 0.1.0),
 * file sha256 a6c28543705f154d55215f6b12ecebdd1208bde6b68ea3b0dd30021b522a09c7. Discriminators are
 * sha256("event:<Name>")[0..8], equal to the IDL's `discriminator` arrays. Verified against real mainnet transactions
 * fetched read-only (test/fixtures/w69_pump_mainnet_events.json): the `Program data:` log line and the emit_cpi inner
 * instruction of the same event decode to the same record.
 *
 * pump.fun emits every event twice: `emit!` (a `Program data: <base64>` log line written while pump is executing) and
 * `emit_cpi!` (a self-CPI whose data is EVENT_IX_TAG + event bytes and whose first account is the program's
 * `__event_authority` PDA, which only pump can sign). Both are decoded here:
 *   - `extractPumpEventsFromLogs`: logsSubscribe / getTransaction logs. A `Program data:` line counts only when the
 *     runtime's own `Program <id> invoke [n]` / `success` lines put pump on top of the invoke stack (a wrapper program can
 *     log any bytes, but it cannot write runtime invoke lines). A broken stack or `Log truncated` refuses the whole tx.
 *   - `extractPumpEventsFromInnerInstructions`: transaction-shaped data (getTransaction json, gRPC transaction stream).
 *
 * Strict decoding: every event has a REQUIRED core prefix and then the IDL's later-appended fields. Bytes that end
 * inside any field, a bool that is not 0/1, a string that is not UTF-8 or is longer than its cap, or a vec longer than its
 * cap is refused. Bytes that end exactly on a field boundary after the core are an older program version (accepted, the
 * missing fields are absent). Bytes after the last known field are a newer appended field (accepted, `trailingBytes`).
 * Anything refused throws `PumpDecodeError` with a stable `code`.
 */
import { DRIFT_PROGRAM_ID, isBlockedProtocol } from '../sol_jito_bot/sol_rpc_safety.mjs';

export const PUMP_PROGRAM_ID = '6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P';
/** pump's `__event_authority` PDA (first account of every emit_cpi self-CPI; verified on the mainnet fixtures). */
export const PUMP_EVENT_AUTHORITY = 'Ce6TQqeHC9p8KetsN6JsjHK7UTZk7nasjjnr7XxXp9F1';
export const WSOL_MINT = 'So11111111111111111111111111111111111111112';
export const DEFAULT_PUBKEY = '11111111111111111111111111111111';
export const PUMP_IDL_SOURCE = Object.freeze({
  repo: 'github.com/pump-fun/pump-public-docs',
  path: 'idl/pump.json',
  commit: 'e244b35ba70864c029411e81ed1bbd4dee4d2926',
  committedAt: '2026-11-27',
  idlName: 'pump',
  idlVersion: '0.1.0',
  sha256: 'a6c28543705f154d55215f6b12ecebdd1208bde6b68ea3b0dd30021b522a09c7',
});
export const PUMP_IDL_TAG = 'pump-public-docs@e244b35b';
/** Anchor `EVENT_IX_TAG` (sha256("anchor:event")[0..8] little-endian u64 0x1d9acb512ea545e4). */
export const EMIT_CPI_TAG = Buffer.from('e445a52e51cb9a1d', 'hex');

export class PumpDecodeError extends Error {
  constructor(code, message) {
    super(message ?? code);
    this.name = 'PumpDecodeError';
    this.code = code;
  }
}

const fail = (code, message) => { throw new PumpDecodeError(code, message); };

// ---------------------------------------------------------------------------------------------------------------------
// Base58 (bitcoin alphabet). Encode is on the hot path (every pubkey of every event); decode only for emit_cpi data.
// ---------------------------------------------------------------------------------------------------------------------
const B58 = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
const B58_MAP = new Int16Array(128).fill(-1);
for (let i = 0; i < B58.length; i++) B58_MAP[B58.charCodeAt(i)] = i;
const B58_SCRATCH = new Uint8Array(64);

export function base58Encode(bytes, start = 0, end = bytes.length) {
  let zeros = 0;
  while (start + zeros < end && bytes[start + zeros] === 0) zeros++;
  const digits = B58_SCRATCH.length >= (end - start) * 2 ? B58_SCRATCH : new Uint8Array((end - start) * 2);
  let length = 0;
  for (let i = start + zeros; i < end; i++) {
    let carry = bytes[i];
    for (let j = 0; j < length; j++) {
      carry += digits[j] << 8;
      digits[j] = carry % 58;
      carry = (carry / 58) | 0;
    }
    while (carry > 0) {
      digits[length++] = carry % 58;
      carry = (carry / 58) | 0;
    }
  }
  let out = '1'.repeat(zeros);
  for (let j = length - 1; j >= 0; j--) out += B58[digits[j]];
  return out;
}

export function base58Decode(text, maxBytes = 4096) {
  if (typeof text !== 'string' || text.length > maxBytes * 2) fail('MALFORMED_BASE58');
  let zeros = 0;
  while (zeros < text.length && text[zeros] === '1') zeros++;
  const bytes = [];
  for (let i = zeros; i < text.length; i++) {
    const code = text.charCodeAt(i);
    const value = code < 128 ? B58_MAP[code] : -1;
    if (value < 0) fail('MALFORMED_BASE58');
    let carry = value;
    for (let j = 0; j < bytes.length; j++) {
      carry += bytes[j] * 58;
      bytes[j] = carry & 0xff;
      carry >>= 8;
    }
    while (carry > 0) {
      bytes.push(carry & 0xff);
      carry >>= 8;
    }
  }
  const out = Buffer.alloc(zeros + bytes.length);
  for (let j = 0; j < bytes.length; j++) out[out.length - 1 - j] = bytes[j];
  if (out.length > maxBytes) fail('MALFORMED_BASE58');
  return out;
}

const BASE64_RE = /^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/;
/** Strict base64 (Buffer.from is lenient: it skips junk and stops at the first bad char). */
export function base64Strict(text, maxBytes = 4096) {
  if (typeof text !== 'string' || !text.length || text.length > Math.ceil(maxBytes / 3) * 4 || !BASE64_RE.test(text)) {
    fail('MALFORMED_BASE64');
  }
  return Buffer.from(text, 'base64');
}

// ---------------------------------------------------------------------------------------------------------------------
// Borsh layouts (field order and types exactly as the IDL; `core` = number of leading fields that must be present).
// ---------------------------------------------------------------------------------------------------------------------
const STRING_CAPS = Object.freeze({ name: 64, symbol: 32, uri: 256, ix_name: 64 });
const MAX_SHAREHOLDERS = 64;

const LAYOUTS = Object.freeze({
  CreateEvent: {
    core: 12,
    fields: [
      ['name', 'string'], ['symbol', 'string'], ['uri', 'string'], ['mint', 'pubkey'], ['bonding_curve', 'pubkey'],
      ['user', 'pubkey'], ['creator', 'pubkey'], ['timestamp', 'i64'], ['virtual_token_reserves', 'u64'],
      ['virtual_sol_reserves', 'u64'], ['real_token_reserves', 'u64'], ['token_total_supply', 'u64'],
      ['token_program', 'pubkey'], ['is_mayhem_mode', 'bool'], ['is_cashback_enabled', 'bool'], ['quote_mint', 'pubkey'],
      ['virtual_quote_reserves', 'u64'], ['creator_fee_bps', 'u64'], ['is_holder_reward', 'bool'], ['depth', 'u8'],
    ],
  },
  TradeEvent: {
    core: 10,
    fields: [
      ['mint', 'pubkey'], ['sol_amount', 'u64'], ['token_amount', 'u64'], ['is_buy', 'bool'], ['user', 'pubkey'],
      ['timestamp', 'i64'], ['virtual_sol_reserves', 'u64'], ['virtual_token_reserves', 'u64'], ['real_sol_reserves', 'u64'],
      ['real_token_reserves', 'u64'], ['fee_recipient', 'pubkey'], ['fee_basis_points', 'u64'], ['fee', 'u64'],
      ['creator', 'pubkey'], ['creator_fee_basis_points', 'u64'], ['creator_fee', 'u64'], ['track_volume', 'bool'],
      ['total_unclaimed_tokens', 'u64'], ['total_claimed_tokens', 'u64'], ['current_sol_volume', 'u64'],
      ['last_update_timestamp', 'i64'], ['ix_name', 'string'], ['mayhem_mode', 'bool'], ['cashback_fee_basis_points', 'u64'],
      ['cashback', 'u64'], ['buyback_fee_basis_points', 'u64'], ['buyback_fee', 'u64'], ['shareholders', 'shareholders'],
      ['quote_mint', 'pubkey'], ['quote_amount', 'u64'], ['virtual_quote_reserves', 'u64'], ['real_quote_reserves', 'u64'],
      ['holder_rewards_bps', 'u64'], ['holder_rewards', 'u64'], ['creator_fee_unclaimed', 'u64'], ['quote_transfer_fee', 'u64'],
      ['block0_fee', 'u64'],
    ],
  },
  CompleteEvent: {
    core: 4,
    fields: [['user', 'pubkey'], ['mint', 'pubkey'], ['bonding_curve', 'pubkey'], ['timestamp', 'i64'], ['quote_mint', 'pubkey']],
  },
  // Emitted after the TradeEvent of the buy that completes the curve: the rest of that buyer's quote input bought
  // `base_out` more tokens (on mainnet the buyer's token delta = TradeEvent.token_amount + base_out).
  PostCompleteBuyEvent: {
    core: 7,
    fields: [
      ['user', 'pubkey'], ['mint', 'pubkey'], ['bonding_curve', 'pubkey'], ['quote_mint', 'pubkey'], ['timestamp', 'i64'],
      ['base_out', 'u64'], ['quote_in', 'u64'], ['fee_basis_points', 'u64'], ['fee', 'u64'], ['creator_fee_basis_points', 'u64'],
      ['creator_fee', 'u64'], ['buyback_fee', 'u64'], ['pool_base_reserves_before', 'u64'], ['pool_quote_reserves_before', 'u64'],
      ['pool_base_reserves_after', 'u64'], ['pool_quote_reserves_after', 'u64'], ['block0_fee', 'u64'],
    ],
  },
  CompletePumpAmmMigrationEvent: {
    core: 8,
    fields: [
      ['user', 'pubkey'], ['mint', 'pubkey'], ['mint_amount', 'u64'], ['sol_amount', 'u64'], ['pool_migration_fee', 'u64'],
      ['bonding_curve', 'pubkey'], ['timestamp', 'i64'], ['pool', 'pubkey'], ['quote_mint', 'pubkey'],
    ],
  },
});

/** Event name -> 8-byte discriminator hex (IDL `discriminator`, = sha256("event:<Name>")[0..8]). */
export const PUMP_EVENT_DISCRIMINATORS = Object.freeze({
  CreateEvent: '1b72a94ddeeb6376',
  TradeEvent: 'bddb7fd34ee661ee',
  CompleteEvent: '5f72619cd42e9808',
  PostCompleteBuyEvent: '6fb06d8b316cd5fb',
  CompletePumpAmmMigrationEvent: 'bde95db95c94ea94',
});
// Discriminator as a little-endian u64 BigInt key: one 8-byte read and one Map lookup per event.
const BY_DISC = new Map(Object.entries(PUMP_EVENT_DISCRIMINATORS).map(([name, hex]) =>
  [Buffer.from(hex, 'hex').readBigUInt64LE(0), name]));

const FIXED = { pubkey: 32, u64: 8, i64: 8, bool: 1, u8: 1 };
const UTF8 = new TextDecoder('utf-8', { fatal: true });

function readField(buf, offset, type, name) {
  const size = FIXED[type];
  if (size !== undefined) {
    if (offset + size > buf.length) return null;
    switch (type) {
      case 'pubkey': return [base58Encode(buf, offset, offset + 32), offset + 32];
      case 'u64': return [buf.readBigUInt64LE(offset), offset + 8];
      case 'i64': return [buf.readBigInt64LE(offset), offset + 8];
      case 'u8': return [buf[offset], offset + 1];
      default: {
        const b = buf[offset];
        if (b > 1) fail('MALFORMED_EVENT', `bool ${name} is ${b}`);
        return [b === 1, offset + 1];
      }
    }
  }
  if (offset + 4 > buf.length) return null;
  const count = buf.readUInt32LE(offset);
  if (type === 'string') {
    const cap = STRING_CAPS[name] ?? 256;
    if (count > cap) fail('MALFORMED_EVENT', `string ${name} longer than ${cap}`);
    const end = offset + 4 + count;
    if (end > buf.length) return null;
    let text;
    try { text = UTF8.decode(buf.subarray(offset + 4, end)); } catch { fail('MALFORMED_EVENT', `string ${name} is not UTF-8`); }
    return [text, end];
  }
  // shareholders: vec<{ address: pubkey, share_bps: u16 }>
  if (count > MAX_SHAREHOLDERS) fail('MALFORMED_EVENT', 'shareholders vec too long');
  const end = offset + 4 + count * 34;
  if (end > buf.length) return null;
  const list = [];
  for (let p = offset + 4; p < end; p += 34) list.push({ address: base58Encode(buf, p, p + 32), share_bps: buf.readUInt16LE(p + 32) });
  return [list, end];
}

/**
 * Decodes ONE event payload (8-byte discriminator + Borsh body). Returns `{ name, fields, trailingBytes }`, or `null` for
 * a pump event this decoder does not consume (admin / fee / volume events). Throws `PumpDecodeError` on anything partial
 * or malformed.
 */
export function decodePumpEvent(bytes) {
  if (!(bytes instanceof Uint8Array)) fail('MALFORMED_EVENT', 'event bytes required');
  const buf = Buffer.isBuffer(bytes) ? bytes : Buffer.from(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (buf.length < 8) fail('PARTIAL_EVENT', 'shorter than a discriminator');
  const name = BY_DISC.get(buf.readBigUInt64LE(0));
  if (!name) return null;
  const { core, fields: layout } = LAYOUTS[name];
  const fields = {};
  let offset = 8;
  for (let i = 0; i < layout.length; i++) {
    if (offset === buf.length && i >= core) break; // older program version: later fields not yet appended
    const [field, type] = layout[i];
    const read = readField(buf, offset, type, field);
    if (!read) fail('PARTIAL_EVENT', `${name} ends inside ${field}`);
    fields[field] = read[0];
    offset = read[1];
  }
  return { name, fields, trailingBytes: buf.length - offset };
}

// ---------------------------------------------------------------------------------------------------------------------
// Log path: invoke-stack attribution of `Program data:` lines.
// ---------------------------------------------------------------------------------------------------------------------
const MAX_LOG_LINES = 4096;
const MAX_LOG_LINE = 16_384;
const INVOKE_RE = /^Program ([1-9A-HJ-NP-Za-km-z]{32,44}) invoke \[(\d{1,2})\]$/;
const EXIT_RE = /^Program ([1-9A-HJ-NP-Za-km-z]{32,44}) (?:success|failed: .*)$/;
const DATA_PREFIX = 'Program data: ';

/**
 * Pump events in a transaction's log, in emission order: `[{ index, name, fields, trailingBytes }]`. Only `Program
 * data:` lines written while pump is the executing program count. Throws `PumpDecodeError` when the log is truncated, the
 * invoke stack is inconsistent, a program id is blocked (Hard Line 5) or a pump data line is malformed or partial.
 */
export function extractPumpEventsFromLogs(logs, { programId = PUMP_PROGRAM_ID } = {}) {
  if (!Array.isArray(logs) || logs.length > MAX_LOG_LINES) fail('MALFORMED_LOGS', 'log array required');
  const stack = [];
  const events = [];
  let dataLines = 0;
  for (const line of logs) {
    if (typeof line !== 'string' || line.length > MAX_LOG_LINE) fail('MALFORMED_LOGS', 'log line');
    if (line.startsWith(DATA_PREFIX)) {
      if (stack[stack.length - 1] !== programId) continue; // another program's data: never attributed to pump
      const body = line.slice(DATA_PREFIX.length);
      if (body.includes(' ')) fail('MALFORMED_EVENT', 'multi-slice pump data line');
      const decoded = decodePumpEvent(base64Strict(body));
      dataLines++;
      if (decoded) events.push({ index: events.length, ...decoded });
      continue;
    }
    if (line.startsWith('Program log: ') || line.startsWith('Program return: ') || line.includes(' consumed ')) continue;
    if (line === 'Log truncated') fail('LOG_TRUNCATED', 'log truncated by the runtime');
    let m = INVOKE_RE.exec(line);
    if (m) {
      if (isBlockedProtocol(m[1]) || m[1] === DRIFT_PROGRAM_ID) fail('BLOCKED_PROTOCOL_DRIFT', 'Drift program in transaction');
      if (Number(m[2]) !== stack.length + 1) fail('MALFORMED_LOGS', 'invoke depth out of order');
      stack.push(m[1]);
      continue;
    }
    m = EXIT_RE.exec(line);
    if (m) {
      if (stack.pop() !== m[1]) fail('MALFORMED_LOGS', 'program exit does not match invoke');
    }
    // Any other runtime line (e.g. "Program is not deployed") carries no pump data and does not move the stack.
  }
  if (stack.length) fail('PARTIAL_LOGS', 'invoke stack not closed');
  return { events, dataLines };
}

// ---------------------------------------------------------------------------------------------------------------------
// Transaction path: emit_cpi inner instructions (getTransaction `json` encoding shape).
// ---------------------------------------------------------------------------------------------------------------------
/**
 * Pump events from emit_cpi inner instructions, in order. `tx` is a getTransaction(`json`) result. An inner instruction
 * counts only when its program is pump, its data starts with EMIT_CPI_TAG and its first account is pump's event
 * authority PDA (only pump can sign for it, so nobody else can forge one).
 */
export function extractPumpEventsFromInnerInstructions(tx, { programId = PUMP_PROGRAM_ID } = {}) {
  const message = tx?.transaction?.message;
  const meta = tx?.meta;
  if (!message || !Array.isArray(message.accountKeys) || !meta || !Array.isArray(meta.innerInstructions ?? [])) {
    fail('MALFORMED_TX', 'transaction shape');
  }
  const keys = [...message.accountKeys, ...(meta.loadedAddresses?.writable ?? []), ...(meta.loadedAddresses?.readonly ?? [])];
  for (const key of keys) {
    if (isBlockedProtocol(key)) fail('BLOCKED_PROTOCOL_DRIFT', 'Drift account in transaction');
  }
  const groups = [...(meta.innerInstructions ?? [])].sort((a, b) => a.index - b.index);
  const events = [];
  for (const group of groups) {
    for (const ix of group.instructions ?? []) {
      if (keys[ix.programIdIndex] !== programId || keys[ix.accounts?.[0]] !== PUMP_EVENT_AUTHORITY) continue;
      const data = base58Decode(ix.data);
      if (data.length < 16 || !data.subarray(0, 8).equals(EMIT_CPI_TAG)) continue;
      const decoded = decodePumpEvent(data.subarray(8));
      if (decoded) events.push({ index: events.length, ...decoded });
    }
  }
  return { events };
}

/** JSON-safe view of a decoded event (BigInt -> decimal string), for fixtures and logs. */
export function eventToJson(event) {
  return JSON.parse(JSON.stringify(event, (_, v) => (typeof v === 'bigint' ? v.toString() : v)));
}
