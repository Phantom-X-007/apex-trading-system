/**
 * APEX Sui Pure Exact-BigInt Read-Only Pool & Flashloan Lender Snapshot Decoder (Lane B).
 *
 * Strictly pure, deterministic, exact-BigInt (zero float / zero Number precision loss above 2^53),
 * zero external dependencies, 100% read-only & disarmed (`LIVE_BROADCAST_CAPABLE = false`):
 *
 *   1. Read-Only RPC & GraphQL Allowlist Guard:
 *        Strictly permits ONLY read-only object/gas-price methods (`sui_multiGetObjects`,
 *        `sui_getObject`, `suix_getReferenceGasPrice`, `sui_getReferenceGasPrice`) and read-only
 *        GraphQL `objects` / `multiGetObjects` / `object` queries. Refuses execution, dry-run,
 *        simulation, and unsafe write methods (`sui_executeTransactionBlock`,
 *        `sui_dryRunTransactionBlock`, GraphQL `mutation`, etc.) fail-closed!
 *   2. CLMM Pool Decoder (`Cetus`, `Turbos`, `Bluefin`, `Momentum`):
 *        Decodes Q64.64 / Q64.96 `current_sqrt_price`, signed `i32` / `Bits` two's-complement
 *        `current_tick_index`, `liquidity` (`u128`), `fee_rate` (`u64`), `tick_spacing`,
 *        `is_pause` / `unlocked` (fail-closed if paused!), and verified tick liquidity deltas.
 *   3. DeepBook V3 CLOB + 0-bps Hot-Potato Flashloan Vault Decoder:
 *        Decodes bids/asks price levels (Q64.64 or DeepBook 1e9 float-scaled in exact BigInt),
 *        `lot_size` / `min_size` / `taker_fee`, and base/quote `flash_loan` vault balances
 *        (emitting normalized 0-bps `DEEPBOOK_V3` lenders).
 *   4. Flashloan Lender Decoder (`DEEPBOOK_V3`, `CETUS_FLASH_SWAP`, `BUCKET`, `SCALLOP`, `NAVI`):
 *        Decodes available reserve liquidity, canonical 64-hex `poolId`, explicit positive swap fee
 *        for `CETUS_FLASH_SWAP` (enforcing PR #706 P2-B pool disjointness), and pause /
 *        borrowing-enabled flags (failing closed on paused/disabled reserves).
 */

import { Buffer } from 'node:buffer';

import {
  MC_MAX_LEVELS,
  quoteDeepBookV3Clob,
} from './deepbook_v3_prescreen.mjs';
import { normalizeSuiAddress, parseTypeTag } from './sui_bcs_ptb.mjs';
import { blake2b256 } from './sui_ed25519_signer.mjs';
import { SUI_REGISTRY_LINEAGE_ORIGINALS } from './sui_registry_onchain_proof.mjs';
import { MAX_OBJECTS_PER_QUERY, redactUrl } from './sui_rpc.mjs';
import {
  BPS,
  FEE_PPM_DENOM,
  MAX_SQRT_PRICE_X64,
  MAX_SQRT_PRICE_X96,
  MIN_SQRT_PRICE_X64,
  MIN_SQRT_PRICE_X96,
  Q64_SHIFT,
  SUI_FLASHLOAN_LENDERS,
  U128_MAX,
  U64_MAX,
  ceilDiv,
  normalizeFlashloanLender,
  normalizeFlashloanSource,
} from './sui_flashloan_optimizer.mjs';

export const SCHEMA = 'apex.sui_mev_bot.pool_snapshot_decoder.v1';
export const LIVE_BROADCAST_CAPABLE = false;

export const READ_ONLY_RPC_METHODS = Object.freeze([
  'sui_multiGetObjects',
  'sui_getObject',
  'suix_getReferenceGasPrice',
  'sui_getReferenceGasPrice',
]);
const READ_ONLY_RPC_METHOD_SET = new Set(READ_ONLY_RPC_METHODS);

export const FORBIDDEN_RPC_METHODS = Object.freeze([
  'sui_executeTransactionBlock',
  'sui_dryRunTransactionBlock',
  'sui_devInspectTransactionBlock',
  'unsafe_moveCall',
  'unsafe_pay',
  'unsafe_paySui',
  'unsafe_payAllSui',
  'unsafe_transferObject',
  'unsafe_transferSui',
  'unsafe_batchTransaction',
  'unsafe_mergeCoins',
  'unsafe_splitCoin',
  'unsafe_splitCoinEqual',
  'unsafe_publish',
  'unsafe_requestAddStake',
  'unsafe_requestWithdrawStake',
]);

export const READ_ONLY_GRAPHQL_ROOT_FIELDS = Object.freeze([
  'objects',
  'multiGetObjects',
  'object',
]);
const READ_ONLY_GRAPHQL_ROOT_SET = new Set(READ_ONLY_GRAPHQL_ROOT_FIELDS);

export const SUPPORTED_CLMM_VENUES = Object.freeze(['cetus', 'turbos', 'bluefin', 'momentum']);
const CLMM_VENUE_SET = new Set(SUPPORTED_CLMM_VENUES);

export const DEEPBOOK_FLOAT_SCALING = 1_000_000_000n;
export const MIN_TICK_X64 = -443_636n;
export const MAX_TICK_X64 = 443_636n;
export const MIN_TICK_X96 = -887_272n;
export const MAX_TICK_X96 = 887_272n;

const CANONICAL_OBJECT_ID_RE = /^0x[0-9a-fA-F]{64}$/;
const UINT_STR_RE = /^[0-9]{1,78}$/;
const SINT_STR_RE = /^-?[0-9]{1,78}$/;
const U32_MAX = 0xffff_ffffn;
const I32_SIGN_BIT = 0x8000_0000n;
const I32_MODULUS = 0x1_0000_0000n;
const I32_MIN = -2_147_483_648n;
const I32_MAX = 2_147_483_647n;
const I128_SIGN_BIT = 1n << 127n;
const I128_MODULUS = 1n << 128n;
const I128_MIN = -(1n << 127n);
const I128_MAX = (1n << 127n) - 1n;
const MAX_GRAPHQL_QUERY_CHARS = 65_536;
const MAX_TICKS = 1_024;

export class SuiPoolSnapshotDecoderError extends Error {
  constructor(code, message) {
    super(`[${code}] ${redactUrl(message)}`);
    this.name = 'SuiPoolSnapshotDecoderError';
    this.code = code;
  }
}

// -----------------------------------------------------------------------------
// 1. Strict Read-Only RPC & GraphQL Allowlist Guards
// -----------------------------------------------------------------------------

export function assertReadOnlyRpcMethod(method) {
  if (typeof method !== 'string' || method.trim().length === 0) {
    throw new SuiPoolSnapshotDecoderError('INVALID_RPC_METHOD', 'RPC method must be a non-empty string');
  }
  const clean = method.trim();
  if (!READ_ONLY_RPC_METHOD_SET.has(clean)) {
    throw new SuiPoolSnapshotDecoderError(
      'FORBIDDEN_RPC_METHOD',
      `RPC method "${clean}" is not in the decoder read-only allowlist`,
    );
  }
  return clean;
}

const FORBIDDEN_GRAPHQL_TOKEN_RE =
  /\b(?:mutation|subscription|executeTransaction|executeTransactionBlock|dryRunTransactionBlock|simulateTransaction|devInspectTransactionBlock)\b/i;

function extractGraphqlRootFields(queryWithoutComments) {
  const openIdx = queryWithoutComments.indexOf('{');
  if (openIdx < 0) return null;
  const header = queryWithoutComments.slice(0, openIdx).trim();
  if (header.length > 0 && !/^query\b/i.test(header)) return null;

  // Walk the top-level selection set `{ ... }` at brace depth 1, ignoring nested blocks and parentheses.
  const roots = [];
  let braceDepth = 0;
  let parenDepth = 0;
  let inString = false;
  let escaped = false;

  for (let i = openIdx; i < queryWithoutComments.length; i += 1) {
    const ch = queryWithoutComments[i];
    if (inString) {
      if (escaped) {
        escaped = false;
      } else if (ch === '\\') {
        escaped = true;
      } else if (ch === '"') {
        inString = false;
      }
      continue;
    }
    if (ch === '"') {
      inString = true;
      continue;
    }
    if (ch === '{') {
      braceDepth += 1;
      continue;
    }
    if (ch === '}') {
      braceDepth -= 1;
      if (braceDepth === 0) {
        // Reject trailing extra operations after closing brace (e.g. a second mutation block).
        const rest = queryWithoutComments.slice(i + 1).trim();
        if (rest.length > 0) return null;
        break;
      }
      continue;
    }
    if (braceDepth !== 1) continue;
    if (ch === '(') {
      parenDepth += 1;
      continue;
    }
    if (ch === ')') {
      parenDepth -= 1;
      if (parenDepth < 0) return null;
      continue;
    }
    if (parenDepth > 0) continue;
    if (/\s|,/.test(ch)) continue;

    // Directives at root selection are rejected fail-closed; fragments (`...`) are also rejected.
    if (ch === '@' || ch === '.') return null;
    const slice = queryWithoutComments.slice(i);
    const match = /^([A-Za-z_][A-Za-z0-9_]*)(?:\s*:\s*([A-Za-z_][A-Za-z0-9_]*))?/.exec(slice);
    if (!match) return null;
    const fieldName = match[2] ?? match[1];
    roots.push(fieldName);
    i += match[0].length - 1;
  }

  if (braceDepth !== 0 || parenDepth !== 0 || inString || roots.length === 0) return null;
  return roots;
}

export function assertReadOnlyGraphqlQuery(query) {
  if (typeof query !== 'string' || query.trim().length === 0 || query.length > MAX_GRAPHQL_QUERY_CHARS) {
    throw new SuiPoolSnapshotDecoderError('INVALID_GRAPHQL_QUERY', 'GraphQL query must be a bounded non-empty string');
  }
  const stripped = query.replace(/#[^\r\n]*/g, ' ').trim();
  if (FORBIDDEN_GRAPHQL_TOKEN_RE.test(stripped)) {
    throw new SuiPoolSnapshotDecoderError(
      'FORBIDDEN_GRAPHQL_OPERATION',
      'GraphQL query contains forbidden write/execution/simulation operation',
    );
  }
  const rootFields = extractGraphqlRootFields(stripped);
  if (!rootFields || rootFields.length === 0) {
    throw new SuiPoolSnapshotDecoderError('INVALID_GRAPHQL_QUERY', 'Unable to verify read-only GraphQL root query');
  }
  for (const field of rootFields) {
    if (!READ_ONLY_GRAPHQL_ROOT_SET.has(field)) {
      throw new SuiPoolSnapshotDecoderError(
        'FORBIDDEN_GRAPHQL_OPERATION',
        `GraphQL root field "${field}" is not in the decoder read-only allowlist`,
      );
    }
  }
  return Object.freeze({ ok: true, rootFields: Object.freeze(rootFields) });
}

export function assertReadOnlyRpcRequest(request) {
  if (typeof request === 'string') {
    const trimmed = request.trim();
    if (trimmed.includes('{')) return assertReadOnlyGraphqlQuery(trimmed);
    return Object.freeze({ ok: true, method: assertReadOnlyRpcMethod(trimmed) });
  }
  if (!request || typeof request !== 'object' || Array.isArray(request)) {
    throw new SuiPoolSnapshotDecoderError('INVALID_RPC_REQUEST', 'RPC request must be a method string or object');
  }
  const hasMethod = request.method !== undefined && request.method !== null;
  const hasQuery = request.query !== undefined && request.query !== null;
  if (hasMethod && hasQuery) {
    throw new SuiPoolSnapshotDecoderError(
      'AMBIGUOUS_RPC_REQUEST',
      'RPC request cannot carry both method and query fields',
    );
  }
  if (typeof request.method === 'string') {
    const method = assertReadOnlyRpcMethod(request.method);
    return Object.freeze({ ok: true, method });
  }
  if (typeof request.query === 'string') {
    return assertReadOnlyGraphqlQuery(request.query);
  }
  throw new SuiPoolSnapshotDecoderError('INVALID_RPC_REQUEST', 'RPC request must declare a read-only method or GraphQL query');
}

const DEFAULT_GQL_OBJECTS_QUERY = `query ApexReadOnlyPoolObjects($keys: [ObjectKey!]!) {
  multiGetObjects(keys: $keys) {
    address
    version
    digest
    owner {
      __typename
      ... on Shared {
        initialSharedVersion
      }
      ... on AddressOwner {
        address {
          address
        }
      }
      ... on ObjectOwner {
        address {
          address
        }
      }
    }
    asMoveObject {
      contents {
        type {
          repr
        }
        json
      }
    }
  }
}`;

/**
 * Fetches Sui objects strictly via the read-only allowlist (`sui_multiGetObjects`, `sui_getObject`,
 * or read-only GraphQL `objects`/`multiGetObjects` query). Never signs, simulates, or executes.
 */
export async function fetchReadOnlySuiObjects({
  rpc = null,
  rpcCall = null,
  graphqlCall = null,
  graphqlQuery = DEFAULT_GQL_OBJECTS_QUERY,
  objectIds = [],
  method = 'sui_multiGetObjects',
} = {}) {
  if (!Array.isArray(objectIds) || objectIds.length === 0) {
    throw new SuiPoolSnapshotDecoderError('INVALID_OBJECT_ID_LIST', 'objectIds must be a non-empty array');
  }
  const canonicalIds = objectIds.map((id, i) => normalizeCanonicalSuiObjectId(id, `objectIds[${i}]`));

  if (typeof graphqlCall === 'function') {
    assertReadOnlyGraphqlQuery(graphqlQuery);
    const out = [];
    for (let i = 0; i < canonicalIds.length; i += MAX_OBJECTS_PER_QUERY) {
      const chunk = canonicalIds.slice(i, i + MAX_OBJECTS_PER_QUERY);
      const res = await graphqlCall(graphqlQuery, { keys: chunk.map((address) => ({ address })) });
      const rows = Array.isArray(res) ? res : (Array.isArray(res?.multiGetObjects) ? res.multiGetObjects : res?.objects?.nodes);
      if (!Array.isArray(rows) || rows.length !== chunk.length) {
        throw new SuiPoolSnapshotDecoderError('INVALID_OBJECTS_REPLY', 'GraphQL read-only object query returned mismatched page');
      }
      out.push(...rows);
    }
    return out;
  }

  if (typeof rpcCall === 'function') {
    const allowed = assertReadOnlyRpcMethod(method);
    if (allowed === 'sui_getObject') {
      const out = [];
      for (const id of canonicalIds) {
        out.push(await rpcCall('sui_getObject', [id, { showContent: true, showOwner: true, showType: true }]));
      }
      return out;
    }
    if (allowed !== 'sui_multiGetObjects') {
      throw new SuiPoolSnapshotDecoderError('UNSUPPORTED_OBJECT_FETCH_METHOD', `Method "${allowed}" does not fetch objects`);
    }
    const out = [];
    for (let i = 0; i < canonicalIds.length; i += MAX_OBJECTS_PER_QUERY) {
      const chunk = canonicalIds.slice(i, i + MAX_OBJECTS_PER_QUERY);
      const rows = await rpcCall('sui_multiGetObjects', [chunk, { showContent: true, showOwner: true, showType: true }]);
      if (!Array.isArray(rows) || rows.length !== chunk.length) {
        throw new SuiPoolSnapshotDecoderError('INVALID_OBJECTS_REPLY', 'sui_multiGetObjects returned mismatched page');
      }
      out.push(...rows);
    }
    return out;
  }

  if (rpc && typeof rpc === 'object') {
    const hasNormalized = typeof rpc.multiGetObjects === 'function';
    const hasJsonRpcMulti = typeof rpc.sui_multiGetObjects === 'function';
    const hasJsonRpcGet = typeof rpc.sui_getObject === 'function';
    if (!hasNormalized && !hasJsonRpcMulti && !hasJsonRpcGet) {
      throw new SuiPoolSnapshotDecoderError('RPC_READ_UNSUPPORTED', 'RPC client lacks read-only object fetch methods');
    }
    if (hasJsonRpcGet && !hasNormalized && !hasJsonRpcMulti) {
      assertReadOnlyRpcMethod('sui_getObject');
      const out = [];
      for (const id of canonicalIds) {
        out.push(await rpc.sui_getObject(id, { showContent: true, showOwner: true, showType: true }));
      }
      return out;
    }
    const out = [];
    for (let i = 0; i < canonicalIds.length; i += MAX_OBJECTS_PER_QUERY) {
      const chunk = canonicalIds.slice(i, i + MAX_OBJECTS_PER_QUERY);
      const rows = hasNormalized
        ? await rpc.multiGetObjects(chunk)
        : await rpc.sui_multiGetObjects(chunk, { showContent: true, showOwner: true, showType: true });
      if (!Array.isArray(rows) || rows.length !== chunk.length) {
        throw new SuiPoolSnapshotDecoderError('INVALID_OBJECTS_REPLY', 'multiGetObjects returned mismatched page');
      }
      out.push(...rows);
    }
    return out;
  }

  throw new SuiPoolSnapshotDecoderError('RPC_REQUIRED', 'A read-only rpc client, rpcCall, or graphqlCall is required');
}

// -----------------------------------------------------------------------------
// 2. Canonical ID & Exact-BigInt Move Field Decoders (Fail-Closed)
// -----------------------------------------------------------------------------

export function normalizeCanonicalSuiObjectId(value, label = 'objectId') {
  if (typeof value !== 'string') {
    throw new SuiPoolSnapshotDecoderError('INVALID_OBJECT_ID', `${label} must be a canonical 64-hex 0x Sui object ID`);
  }
  const trimmed = value.trim();
  if (!CANONICAL_OBJECT_ID_RE.test(trimmed)) {
    throw new SuiPoolSnapshotDecoderError('INVALID_OBJECT_ID', `${label} must match 0x[0-9a-fA-F]{64}`);
  }
  const lower = trimmed.toLowerCase();
  if (BigInt(lower) === 0n) {
    throw new SuiPoolSnapshotDecoderError('INVALID_OBJECT_ID', `${label} cannot be the zero object ID`);
  }
  return lower;
}

function strictUint(value, label, min = 0n, max = U128_MAX) {
  let n;
  if (typeof value === 'bigint') {
    n = value;
  } else if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!UINT_STR_RE.test(trimmed)) {
      throw new SuiPoolSnapshotDecoderError('INVALID_UINT', `${label} must be a non-negative integer`);
    }
    n = BigInt(trimmed);
  } else if (typeof value === 'number') {
    if (!Number.isSafeInteger(value) || value < 0) {
      throw new SuiPoolSnapshotDecoderError('INVALID_UINT', `${label} must be a non-negative safe integer or BigInt/decimal string`);
    }
    n = BigInt(value);
  } else {
    throw new SuiPoolSnapshotDecoderError('INVALID_UINT', `${label} is missing or non-integer`);
  }
  if (n < min || n > max) {
    throw new SuiPoolSnapshotDecoderError('OUT_OF_RANGE', `${label} out of allowed bounds`);
  }
  return n;
}

function strictSigned(value, label, min, max) {
  let n;
  if (typeof value === 'bigint') {
    n = value;
  } else if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!SINT_STR_RE.test(trimmed)) {
      throw new SuiPoolSnapshotDecoderError('INVALID_SINT', `${label} must be an integer`);
    }
    n = BigInt(trimmed);
  } else if (typeof value === 'number') {
    if (!Number.isSafeInteger(value)) {
      throw new SuiPoolSnapshotDecoderError('INVALID_SINT', `${label} must be a safe integer or BigInt/decimal string`);
    }
    n = BigInt(value);
  } else {
    throw new SuiPoolSnapshotDecoderError('INVALID_SINT', `${label} is missing or non-integer`);
  }
  if (n < min || n > max) {
    throw new SuiPoolSnapshotDecoderError('OUT_OF_RANGE', `${label} out of allowed signed bounds`);
  }
  return n;
}

function strictBool(value, label) {
  if (typeof value !== 'boolean') {
    throw new SuiPoolSnapshotDecoderError('INVALID_BOOL', `${label} must be a strict boolean`);
  }
  return value;
}

function unwrapFields(obj) {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return null;
  if (obj.fields && typeof obj.fields === 'object' && !Array.isArray(obj.fields)) return obj.fields;
  return obj;
}

/**
 * Decodes Sui Move `integer_mate::i32::I32` (`{ bits: u32 }` two's-complement wrapping)
 * or direct signed integer in `[-2^31, 2^31 - 1]` as exact `BigInt`.
 */
export function decodeSuiI32(raw, label = 'i32') {
  if (raw === null || raw === undefined) {
    throw new SuiPoolSnapshotDecoderError('INVALID_I32', `${label} is missing`);
  }
  if (typeof raw === 'object' && !Array.isArray(raw)) {
    const inner = unwrapFields(raw);
    if (!inner || !Object.hasOwn(inner, 'bits')) {
      throw new SuiPoolSnapshotDecoderError('INVALID_I32', `${label} struct must contain u32 "bits"`);
    }
    const bits = strictUint(inner.bits, `${label}.bits`, 0n, U32_MAX);
    return bits >= I32_SIGN_BIT ? bits - I32_MODULUS : bits;
  }
  return strictSigned(raw, label, I32_MIN, I32_MAX);
}

/**
 * Decodes Sui Move `integer_mate::i128::I128` (`{ bits: u128 }` two's-complement wrapping)
 * or direct signed integer in `[-2^127, 2^127 - 1]` as exact `BigInt`.
 */
export function decodeSuiI128(raw, label = 'i128') {
  if (raw === null || raw === undefined) {
    throw new SuiPoolSnapshotDecoderError('INVALID_I128', `${label} is missing`);
  }
  if (typeof raw === 'object' && !Array.isArray(raw)) {
    const inner = unwrapFields(raw);
    if (!inner || !Object.hasOwn(inner, 'bits')) {
      throw new SuiPoolSnapshotDecoderError('INVALID_I128', `${label} struct must contain u128 "bits"`);
    }
    const bits = strictUint(inner.bits, `${label}.bits`, 0n, U128_MAX);
    return bits >= I128_SIGN_BIT ? bits - I128_MODULUS : bits;
  }
  return strictSigned(raw, label, I128_MIN, I128_MAX);
}

function decodeMoveBalance(raw, label) {
  if (raw === null || raw === undefined) {
    throw new SuiPoolSnapshotDecoderError('MISSING_BALANCE', `${label} is missing`);
  }
  if (typeof raw === 'object' && !Array.isArray(raw)) {
    const inner = unwrapFields(raw);
    if (inner && Object.hasOwn(inner, 'value')) {
      return strictUint(inner.value, `${label}.value`, 0n, U128_MAX);
    }
    if (inner && Object.hasOwn(inner, 'balance')) {
      return decodeMoveBalance(inner.balance, `${label}.balance`);
    }
    throw new SuiPoolSnapshotDecoderError('INVALID_BALANCE', `${label} object lacks balance value`);
  }
  return strictUint(raw, label, 0n, U128_MAX);
}

function pickDefined(obj, keys) {
  if (!obj || typeof obj !== 'object') return { found: false, key: null, value: undefined };
  for (const key of keys) {
    if (Object.hasOwn(obj, key) && obj[key] !== undefined && obj[key] !== null) {
      return { found: true, key, value: obj[key] };
    }
  }
  return { found: false, key: null, value: undefined };
}

function extractOwnerSharedVersion(owner) {
  if (!owner || typeof owner !== 'object') return null;
  if (owner.kind === 'Shared' && owner.initialSharedVersion !== undefined && owner.initialSharedVersion !== null) {
    return strictUint(owner.initialSharedVersion, 'owner.initialSharedVersion', 1n, U64_MAX);
  }
  if (owner.__typename === 'Shared' && owner.initialSharedVersion !== undefined && owner.initialSharedVersion !== null) {
    return strictUint(owner.initialSharedVersion, 'owner.initialSharedVersion', 1n, U64_MAX);
  }
  if (owner.Shared && typeof owner.Shared === 'object' && owner.Shared.initial_shared_version !== undefined) {
    return strictUint(owner.Shared.initial_shared_version, 'owner.Shared.initial_shared_version', 1n, U64_MAX);
  }
  return null;
}

/**
 * Extracts canonical Sui Move object metadata & fields from JSON-RPC (`sui_multiGetObjects` /
 * `sui_getObject`), GraphQL (`objects` / `multiGetObjects`), or normalized `sui_rpc.mjs` objects.
 */
export function extractMoveObjectEnvelope(rawObject, { expectedObjectId = null } = {}) {
  if (!rawObject || typeof rawObject !== 'object' || Array.isArray(rawObject)) {
    throw new SuiPoolSnapshotDecoderError('INVALID_OBJECT', 'Sui object payload must be a non-null object');
  }
  if (rawObject.error && !rawObject.data) {
    throw new SuiPoolSnapshotDecoderError('OBJECT_RPC_ERROR', 'Sui object payload reported an RPC error');
  }

  const node = rawObject.data && typeof rawObject.data === 'object' && !Array.isArray(rawObject.data)
    ? rawObject.data
    : rawObject;

  const rawId = node.objectId ?? node.address ?? node.id;
  const objectId = normalizeCanonicalSuiObjectId(
    typeof rawId === 'object' && rawId !== null ? rawId.id : rawId,
    'objectId',
  );
  if (expectedObjectId !== null && expectedObjectId !== undefined) {
    const expected = normalizeCanonicalSuiObjectId(expectedObjectId, 'expectedObjectId');
    if (objectId !== expected) {
      throw new SuiPoolSnapshotDecoderError('OBJECT_ID_MISMATCH', `Expected ${expected} but decoded ${objectId}`);
    }
  }

  if (node.content && typeof node.content === 'object' && node.content.dataType !== undefined &&
      node.content.dataType !== 'moveObject') {
    throw new SuiPoolSnapshotDecoderError('NOT_MOVE_OBJECT', 'Sui object content is not a moveObject');
  }

  const fields =
    (node.content?.fields && typeof node.content.fields === 'object' && !Array.isArray(node.content.fields)
      ? node.content.fields
      : null) ??
    (node.asMoveObject?.contents?.json && typeof node.asMoveObject.contents.json === 'object' &&
      !Array.isArray(node.asMoveObject.contents.json)
      ? node.asMoveObject.contents.json
      : null) ??
    (node.json && typeof node.json === 'object' && !Array.isArray(node.json) ? node.json : null) ??
    (node.fields && typeof node.fields === 'object' && !Array.isArray(node.fields) ? node.fields : null);

  if (!fields) {
    throw new SuiPoolSnapshotDecoderError('MISSING_OBJECT_FIELDS', `Sui object ${objectId} has no Move fields`);
  }

  const type =
    (typeof node.content?.type === 'string' ? node.content.type : null) ??
    (typeof node.asMoveObject?.contents?.type?.repr === 'string' ? node.asMoveObject.contents.type.repr : null) ??
    (typeof node.type === 'string' ? node.type : null);

  const objectVersion = node.version !== undefined && node.version !== null
    ? strictUint(node.version, 'object.version', 1n, U64_MAX)
    : null;
  const objectDigest = typeof node.digest === 'string' && node.digest.trim().length > 0
    ? node.digest.trim()
    : null;
  const initialSharedVersion = extractOwnerSharedVersion(node.owner);

  return Object.freeze({
    objectId,
    objectVersion,
    objectDigest,
    initialSharedVersion,
    type,
    fields,
  });
}

function parsePoolCoinTypes(typeRepr) {
  if (typeof typeRepr !== 'string' || !typeRepr.includes('<')) return { coinTypeA: null, coinTypeB: null };
  try {
    const ast = parseTypeTag(typeRepr);
    if (ast.kind === 'struct' && Array.isArray(ast.typeParams) && ast.typeParams.length >= 2) {
      const render = (tag) => {
        if (typeof tag === 'string') return tag;
        if (tag.kind === 'primitive') return tag.name;
        if (tag.kind === 'vector') return `vector<${render(tag.inner)}>`;
        if (tag.kind === 'struct') {
          const params = tag.typeParams?.length ? `<${tag.typeParams.map(render).join(', ')}>` : '';
          return `${tag.address}::${tag.module}::${tag.name}${params}`;
        }
        return null;
      };
      return { coinTypeA: render(ast.typeParams[0]), coinTypeB: render(ast.typeParams[1]) };
    }
  } catch {
    // Non-standard or omitted generic type representation
  }
  return { coinTypeA: null, coinTypeB: null };
}

function inferClmmVenue(explicitVenue, typeRepr, fields = null) {
  if (explicitVenue !== null && explicitVenue !== undefined) {
    const v = String(explicitVenue).trim().toLowerCase();
    if (!CLMM_VENUE_SET.has(v)) {
      throw new SuiPoolSnapshotDecoderError('UNSUPPORTED_CLMM_VENUE', `Unsupported CLMM venue "${v}"`);
    }
    return v;
  }
  const lower = String(typeRepr ?? '').toLowerCase();
  if (lower.includes('cetus')) return 'cetus';
  if (lower.includes('turbos')) return 'turbos';
  if (lower.includes('bluefin')) return 'bluefin';
  if (lower.includes('momentum') || lower.includes('mmt')) return 'momentum';
  // Sui mainnet CLMM pool types are `0x<pkg>::pool::Pool<...>`; infer venue from distinctive Move struct fields.
  if (fields && typeof fields === 'object') {
    if (Object.hasOwn(fields, 'unlocked') && Object.hasOwn(fields, 'tick_current_index')) return 'turbos';
    if (Object.hasOwn(fields, 'is_paused') || Object.hasOwn(fields, 'ticks_manager')) return 'bluefin';
    if (Object.hasOwn(fields, 'swap_fee_rate') || Object.hasOwn(fields, 'tick_index')) return 'momentum';
    if (Object.hasOwn(fields, 'current_sqrt_price') && Object.hasOwn(fields, 'current_tick_index') && Object.hasOwn(fields, 'is_pause')) {
      return 'cetus';
    }
  }
  throw new SuiPoolSnapshotDecoderError('UNSUPPORTED_CLMM_VENUE', 'Cannot infer CLMM venue; pass explicit venue option');
}

function assertClmmNotPaused(fields, venue) {
  const pauseField = pickDefined(fields, ['is_pause', 'is_paused', 'paused']);
  const unlockedField = pickDefined(fields, ['unlocked']);

  if (!pauseField.found && !unlockedField.found) {
    throw new SuiPoolSnapshotDecoderError('MISSING_PAUSE_FLAG', `CLMM ${venue} pool lacks explicit is_pause/unlocked flag`);
  }
  if (pauseField.found) {
    const paused = strictBool(pauseField.value, `pool.${pauseField.key}`);
    if (paused) {
      throw new SuiPoolSnapshotDecoderError('POOL_PAUSED', `CLMM ${venue} pool is paused (${pauseField.key}=true)`);
    }
  }
  if (unlockedField.found) {
    const unlocked = strictBool(unlockedField.value, 'pool.unlocked');
    if (!unlocked) {
      throw new SuiPoolSnapshotDecoderError('POOL_PAUSED', `CLMM ${venue} pool is locked/paused (unlocked=false)`);
    }
  }
}

function decodeAndVerifyClmmTicks(rawTicks, {
  currentSqrtPrice,
  currentTickIndex,
  liquidity,
  tickSpacing,
  minSqrt,
  maxSqrt,
  minTick,
  maxTick,
  priceShift,
  aToB,
}) {
  if (rawTicks === null || rawTicks === undefined) return [];
  if (!Array.isArray(rawTicks) || rawTicks.length > MAX_TICKS) {
    throw new SuiPoolSnapshotDecoderError('INVALID_TICKS', `CLMM ticks must be an array with <= ${MAX_TICKS} entries`);
  }

  const parsed = [];
  const seenIndices = new Set();
  const seenPrices = new Set();

  for (let i = 0; i < rawTicks.length; i += 1) {
    const raw = rawTicks[i];
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
      throw new SuiPoolSnapshotDecoderError('INVALID_TICK', `ticks[${i}] must be an object`);
    }
    const f = unwrapFields(raw.content?.fields ?? raw.asMoveObject?.contents?.json ?? raw.json ?? raw);
    if (!f || typeof f !== 'object') {
      throw new SuiPoolSnapshotDecoderError('INVALID_TICK', `ticks[${i}] lacks fields`);
    }

    const idxPick = pickDefined(f, ['index', 'tick_index', 'tickIndex']);
    let tickIndex = null;
    if (idxPick.found) {
      tickIndex = decodeSuiI32(idxPick.value, `ticks[${i}].${idxPick.key}`);
      if (tickIndex < minTick || tickIndex > maxTick) {
        throw new SuiPoolSnapshotDecoderError('TICK_OUT_OF_RANGE', `ticks[${i}] index outside [${minTick}, ${maxTick}]`);
      }
      if (tickIndex % tickSpacing !== 0n) {
        throw new SuiPoolSnapshotDecoderError('TICK_SPACING_VIOLATION', `ticks[${i}] index not aligned with tickSpacing`);
      }
      const idxKey = tickIndex.toString();
      if (seenIndices.has(idxKey)) {
        throw new SuiPoolSnapshotDecoderError('DUPLICATE_TICK', `Duplicate tick index ${idxKey}`);
      }
      seenIndices.add(idxKey);
    }

    const priceKeys = priceShift === 96
      ? ['sqrt_price_x96', 'sqrtPriceX96', 'sqrt_price', 'sqrtPrice']
      : ['sqrt_price_x64', 'sqrtPriceX64', 'sqrt_price', 'sqrtPrice'];
    const pricePick = pickDefined(f, priceKeys);
    if (!pricePick.found) {
      throw new SuiPoolSnapshotDecoderError('MISSING_TICK_SQRT_PRICE', `ticks[${i}] missing sqrt_price`);
    }
    const tickSqrt = strictUint(pricePick.value, `ticks[${i}].${pricePick.key}`, minSqrt, maxSqrt);
    const priceKey = tickSqrt.toString();
    if (seenPrices.has(priceKey)) {
      throw new SuiPoolSnapshotDecoderError('DUPLICATE_TICK', `Duplicate tick sqrtPrice at ticks[${i}]`);
    }
    seenPrices.add(priceKey);

    if (tickIndex !== null) {
      if (tickIndex < currentTickIndex && tickSqrt > currentSqrtPrice) {
        throw new SuiPoolSnapshotDecoderError('TICK_PRICE_INCONSISTENT', `ticks[${i}] index < currentTickIndex but sqrtPrice > currentSqrtPrice`);
      }
      if (tickIndex > currentTickIndex && tickSqrt < currentSqrtPrice) {
        throw new SuiPoolSnapshotDecoderError('TICK_PRICE_INCONSISTENT', `ticks[${i}] index > currentTickIndex but sqrtPrice < currentSqrtPrice`);
      }
    }

    const liqNetPick = pickDefined(f, ['liquidity_net', 'liquidityNet']);
    if (!liqNetPick.found) {
      throw new SuiPoolSnapshotDecoderError('MISSING_TICK_LIQUIDITY_NET', `ticks[${i}] missing liquidity_net`);
    }
    const liquidityNet = decodeSuiI128(liqNetPick.value, `ticks[${i}].${liqNetPick.key}`);

    const liqGrossPick = pickDefined(f, ['liquidity_gross', 'liquidityGross']);
    let liquidityGross = null;
    if (liqGrossPick.found) {
      liquidityGross = strictUint(liqGrossPick.value, `ticks[${i}].${liqGrossPick.key}`, 0n, U128_MAX);
      const absNet = liquidityNet < 0n ? -liquidityNet : liquidityNet;
      if (absNet > liquidityGross) {
        throw new SuiPoolSnapshotDecoderError('TICK_LIQUIDITY_DELTA_INVALID', `ticks[${i}] |liquidityNet| exceeds liquidityGross`);
      }
    }

    parsed.push(Object.freeze({
      ...(tickIndex !== null ? { tickIndex } : {}),
      ...(priceShift === 96 ? { sqrtPriceX96: tickSqrt } : { sqrtPriceX64: tickSqrt }),
      sqrtPrice: tickSqrt,
      liquidityNet,
      ...(liquidityGross !== null ? { liquidityGross } : {}),
    }));
  }

  if (typeof aToB === 'boolean') {
    const directional = parsed.filter((t) => (aToB ? t.sqrtPrice <= currentSqrtPrice : t.sqrtPrice > currentSqrtPrice));
    directional.sort((x, y) => {
      if (x.sqrtPrice === y.sqrtPrice) return 0;
      return aToB ? (x.sqrtPrice > y.sqrtPrice ? -1 : 1) : (x.sqrtPrice < y.sqrtPrice ? -1 : 1);
    });
    // Verify that crossing ticks sequentially in swap direction never drives active liquidity out of [0, u128::MAX].
    let runningLiq = liquidity;
    for (let i = 0; i < directional.length; i += 1) {
      const t = directional[i];
      runningLiq = aToB ? runningLiq - t.liquidityNet : runningLiq + t.liquidityNet;
      if (runningLiq < 0n || runningLiq > U128_MAX) {
        throw new SuiPoolSnapshotDecoderError(
          'CLMM_TICK_LIQUIDITY_DELTA_INVALID',
          `Crossing directional tick ${i} drove active liquidity out of [0, u128::MAX]`,
        );
      }
    }
    return directional;
  }

  // Unoriented: verify both left-crossing and right-crossing liquidity deltas independently.
  const leftTicks = parsed
    .filter((t) => t.sqrtPrice <= currentSqrtPrice)
    .sort((x, y) => (x.sqrtPrice > y.sqrtPrice ? -1 : 1));
  let leftLiq = liquidity;
  for (let i = 0; i < leftTicks.length; i += 1) {
    leftLiq -= leftTicks[i].liquidityNet;
    if (leftLiq < 0n || leftLiq > U128_MAX) {
      throw new SuiPoolSnapshotDecoderError('CLMM_TICK_LIQUIDITY_DELTA_INVALID', `Left tick ${i} liquidity delta invalid`);
    }
  }
  const rightTicks = parsed
    .filter((t) => t.sqrtPrice > currentSqrtPrice)
    .sort((x, y) => (x.sqrtPrice < y.sqrtPrice ? -1 : 1));
  let rightLiq = liquidity;
  for (let i = 0; i < rightTicks.length; i += 1) {
    rightLiq += rightTicks[i].liquidityNet;
    if (rightLiq < 0n || rightLiq > U128_MAX) {
      throw new SuiPoolSnapshotDecoderError('CLMM_TICK_LIQUIDITY_DELTA_INVALID', `Right tick ${i} liquidity delta invalid`);
    }
  }
  parsed.sort((x, y) => (x.sqrtPrice < y.sqrtPrice ? -1 : 1));
  return parsed;
}

// -----------------------------------------------------------------------------
// 3. CLMM Pool Decoder (`Cetus`, `Turbos`, `Bluefin`, `Momentum`)
// -----------------------------------------------------------------------------

export function decodeClmmPoolSnapshot(rawObject, {
  venue = null,
  aToB = null,
  ticks = null,
  priceShift = null,
  sqrtPriceLimit = null,
  expectedObjectId = null,
} = {}) {
  if (aToB !== null && aToB !== undefined && typeof aToB !== 'boolean') {
    throw new SuiPoolSnapshotDecoderError('INVALID_DIRECTION', 'aToB must be boolean or null');
  }
  const env = extractMoveObjectEnvelope(rawObject, { expectedObjectId });
  const f = env.fields;
  const resolvedVenue = inferClmmVenue(venue, env.type, f);
  assertClmmNotPaused(f, resolvedVenue);

  const isQ96 = priceShift === 96 || priceShift === 96n ||
    Object.hasOwn(f, 'current_sqrt_price_x96') || Object.hasOwn(f, 'sqrt_price_x96');
  const shift = isQ96 ? 96 : 64;
  const minSqrt = isQ96 ? MIN_SQRT_PRICE_X96 : MIN_SQRT_PRICE_X64;
  const maxSqrt = isQ96 ? MAX_SQRT_PRICE_X96 : MAX_SQRT_PRICE_X64;
  const minTick = isQ96 ? MIN_TICK_X96 : MIN_TICK_X64;
  const maxTick = isQ96 ? MAX_TICK_X96 : MAX_TICK_X64;

  const sqrtPick = pickDefined(f, isQ96
    ? ['current_sqrt_price_x96', 'sqrt_price_x96', 'current_sqrt_price', 'sqrt_price']
    : ['current_sqrt_price', 'sqrt_price', 'current_sqrt_price_x64', 'sqrt_price_x64']);
  if (!sqrtPick.found) {
    throw new SuiPoolSnapshotDecoderError('MISSING_SQRT_PRICE', `CLMM ${resolvedVenue} pool missing current_sqrt_price`);
  }
  const sqrtPrice = strictUint(sqrtPick.value, `pool.${sqrtPick.key}`, minSqrt, maxSqrt);

  const tickIdxPick = pickDefined(f, ['current_tick_index', 'tick_current_index', 'tick_index']);
  if (!tickIdxPick.found) {
    throw new SuiPoolSnapshotDecoderError('MISSING_TICK_INDEX', `CLMM ${resolvedVenue} pool missing current_tick_index`);
  }
  const currentTickIndex = decodeSuiI32(tickIdxPick.value, `pool.${tickIdxPick.key}`);
  if (currentTickIndex < minTick || currentTickIndex > maxTick) {
    throw new SuiPoolSnapshotDecoderError('TICK_OUT_OF_RANGE', `CLMM ${resolvedVenue} current_tick_index out of range`);
  }

  const liqPick = pickDefined(f, ['liquidity']);
  if (!liqPick.found) {
    throw new SuiPoolSnapshotDecoderError('MISSING_LIQUIDITY', `CLMM ${resolvedVenue} pool missing liquidity`);
  }
  const liquidity = strictUint(liqPick.value, 'pool.liquidity', 0n, U128_MAX);

  const feePick = pickDefined(f, ['fee_rate', 'swap_fee_rate', 'fee']);
  if (!feePick.found) {
    throw new SuiPoolSnapshotDecoderError('MISSING_FEE_RATE', `CLMM ${resolvedVenue} pool missing fee_rate`);
  }
  const feePpm = strictUint(feePick.value, `pool.${feePick.key}`, 0n, FEE_PPM_DENOM - 1n);

  const ticksMgr = unwrapFields(f.ticks_manager);
  const spacingPick = pickDefined(f, ['tick_spacing']).found
    ? pickDefined(f, ['tick_spacing'])
    : pickDefined(ticksMgr, ['tick_spacing']);
  if (!spacingPick.found) {
    throw new SuiPoolSnapshotDecoderError('MISSING_TICK_SPACING', `CLMM ${resolvedVenue} pool missing tick_spacing`);
  }
  const tickSpacing = strictUint(spacingPick.value, 'pool.tick_spacing', 1n, 65_535n);

  const rawTicks = ticks !== null && ticks !== undefined ? ticks : (Array.isArray(f.ticks) ? f.ticks : []);
  const verifiedTicks = decodeAndVerifyClmmTicks(rawTicks, {
    currentSqrtPrice: sqrtPrice,
    currentTickIndex,
    liquidity,
    tickSpacing,
    minSqrt,
    maxSqrt,
    minTick,
    maxTick,
    priceShift: shift,
    aToB: typeof aToB === 'boolean' ? aToB : null,
  });

  let limit = null;
  if (sqrtPriceLimit !== null && sqrtPriceLimit !== undefined) {
    limit = strictUint(sqrtPriceLimit, 'sqrtPriceLimit', minSqrt, maxSqrt);
    if (typeof aToB === 'boolean' && (aToB ? limit >= sqrtPrice : limit <= sqrtPrice)) {
      throw new SuiPoolSnapshotDecoderError('INVALID_SQRT_PRICE_LIMIT', 'sqrtPriceLimit must lie strictly in swap direction');
    }
  }

  const { coinTypeA, coinTypeB } = parsePoolCoinTypes(env.type);
  const coinAPick = pickDefined(f, ['coin_a', 'coinA', 'balance_a']);
  const coinBPick = pickDefined(f, ['coin_b', 'coinB', 'balance_b']);
  const reserveA = coinAPick.found ? decodeMoveBalance(coinAPick.value, `pool.${coinAPick.key}`) : null;
  const reserveB = coinBPick.found ? decodeMoveBalance(coinBPick.value, `pool.${coinBPick.key}`) : null;

  return Object.freeze({
    schema: SCHEMA,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    kind: 'clmm',
    venue: resolvedVenue,
    poolId: env.objectId,
    objectVersion: env.objectVersion,
    objectDigest: env.objectDigest,
    initialSharedVersion: env.initialSharedVersion,
    moveType: env.type,
    coinTypeA,
    coinTypeB,
    ...(typeof aToB === 'boolean' ? { aToB } : {}),
    priceShift: shift,
    ...(isQ96 ? { sqrtPriceX96: sqrtPrice } : { sqrtPriceX64: sqrtPrice }),
    ...(limit !== null ? (isQ96 ? { sqrtPriceLimitX96: limit } : { sqrtPriceLimitX64: limit }) : {}),
    currentTickIndex,
    tickSpacing,
    liquidity,
    feePpm,
    paused: false,
    ...(reserveA !== null ? { reserveA } : {}),
    ...(reserveB !== null ? { reserveB } : {}),
    ticks: Object.freeze(verifiedTicks),
    sharedObjectRef: env.initialSharedVersion !== null
      ? Object.freeze([env.objectId, env.initialSharedVersion, true])
      : null,
  });
}

/** Orients an already-decoded CLMM pool for `aToB` (`true`/`false`), filtering & verifying ticks in direction. */
export function orientClmmPoolSnapshot(pool, aToB) {
  if (!pool || typeof pool !== 'object' || pool.kind !== 'clmm') {
    throw new SuiPoolSnapshotDecoderError('INVALID_POOL', 'orientClmmPoolSnapshot requires a decoded CLMM pool');
  }
  if (typeof aToB !== 'boolean') {
    throw new SuiPoolSnapshotDecoderError('INVALID_DIRECTION', 'aToB must be boolean');
  }
  const isQ96 = pool.priceShift === 96;
  const currentSqrtPrice = isQ96 ? pool.sqrtPriceX96 : pool.sqrtPriceX64;
  const directional = (pool.ticks ?? []).filter((t) => {
    const p = t.sqrtPrice ?? (isQ96 ? t.sqrtPriceX96 : t.sqrtPriceX64);
    return aToB ? p <= currentSqrtPrice : p > currentSqrtPrice;
  });
  directional.sort((x, y) => {
    const px = x.sqrtPrice ?? (isQ96 ? x.sqrtPriceX96 : x.sqrtPriceX64);
    const py = y.sqrtPrice ?? (isQ96 ? y.sqrtPriceX96 : y.sqrtPriceX64);
    return aToB ? (px > py ? -1 : 1) : (px < py ? -1 : 1);
  });
  return Object.freeze({
    ...pool,
    aToB,
    ticks: Object.freeze(directional),
  });
}

// -----------------------------------------------------------------------------
// 3b. W69 sizing soundness: Cetus tick math + a quote leg bounded to its KNOWN tick range
// -----------------------------------------------------------------------------

// Cetus `tick_math::get_sqrt_price_at_tick` (Q64.64), bit for bit: entry i is sqrt(1.0001)^(-/+ 2^i) as Q64 / Q96.
// Checked 2026-12-07 against 173 of 173 live ticks of mainnet pool 0x6c545e78... (index -> stored sqrt_price).
const CETUS_NEG_TICK_RATIOS = Object.freeze([
  18445821805675392311n, 18444899583751176498n, 18443055278223354162n, 18439367220385604838n, 18431993317065449817n,
  18417254355718160513n, 18387811781193591352n, 18329067761203520168n, 18212142134806087854n, 17980523815641551639n,
  17526086738831147013n, 16651378430235024244n, 15030750278693429944n, 12247334978882834399n, 8131365268884726200n,
  3584323654723342297n, 696457651847595233n, 26294789957452057n, 37481735321082n]);
const CETUS_POS_TICK_RATIOS = Object.freeze([
  79232123823359799118286999567n, 79236085330515764027303304731n, 79244008939048815603706035061n,
  79259858533276714757314932305n, 79291567232598584799939703904n, 79355022692464371645785046466n,
  79482085999252804386437311141n, 79736823300114093921829183326n, 80248749790819932309965073892n,
  81282483887344747381513967011n, 83390072131320151908154831281n, 87770609709833776024991924138n,
  97234110755111693312479820773n, 119332217159966728226237229890n, 179736315981702064433883588727n,
  407748233172238350107850275304n, 2098478828474011932436660412517n, 55581415166113811149459800483533n,
  38992368544603139932233054999993551n]);

export function cetusSqrtPriceAtTick(tick) {
  if (typeof tick !== 'bigint' || tick < MIN_TICK_X64 || tick > MAX_TICK_X64) {
    throw new SuiPoolSnapshotDecoderError('TICK_OUT_OF_RANGE', 'Cetus tick index out of range');
  }
  const abs = tick < 0n ? -tick : tick;
  const [table, shift] = tick < 0n ? [CETUS_NEG_TICK_RATIOS, 64n] : [CETUS_POS_TICK_RATIOS, 96n];
  let ratio = abs & 1n ? table[0] : 1n << shift;
  for (let i = 1; i < table.length; i += 1) if (abs & (1n << BigInt(i))) ratio = (ratio * table[i]) >> shift;
  return tick < 0n ? ratio : ratio >> 32n;
}

const tickNodeError = (message) => new SuiPoolSnapshotDecoderError('INVALID_TICK_NODE', message);
const FRAMEWORK_0X2 = normalizeSuiAddress('0x2');
const FRAMEWORK_ADDR_SET = new Set(['0x1', '0x2', '0x3'].map(normalizeSuiAddress));
const CETUS_ORIGINAL_PKG = normalizeSuiAddress(SUI_REGISTRY_LINEAGE_ORIGINALS.cetus_clmm);
const VALID_CETUS_NODE_TYPES = new Set();

/**
 * Dynamic-field object id of the Cetus skip-list node keyed `score: u64` under `parent` (`derive_dynamic_field_id`):
 * `blake2b256(0xf0 || parent || len(key) as u64 LE || key || BCS(TypeTag::U64))`. Checked against 173 live Cetus nodes.
 */
export function cetusTickNodeId(parent, score) {
  const canonicalParent = normalizeCanonicalSuiObjectId(parent, 'tick table parent');
  const canonicalScore = strictUint(score, 'tick node score', 0n, 2n * MAX_TICK_X64);
  const key = Buffer.alloc(16);
  key.writeBigUInt64LE(8n, 0);
  key.writeBigUInt64LE(canonicalScore, 8);
  return `0x${blake2b256(Buffer.concat([Buffer.from([0xf0]), Buffer.from(canonicalParent.slice(2), 'hex'), key, Buffer.from([0x02])])).toString('hex')}`;
}

function isCetusTickNodeType(typeRepr) {
  if (typeof typeRepr !== 'string') return false;
  if (VALID_CETUS_NODE_TYPES.has(typeRepr)) return true;
  try {
    const ast = parseTypeTag(typeRepr);
    if (ast.kind !== 'struct' || ast.address !== FRAMEWORK_0X2 ||
        ast.module !== 'dynamic_field' || ast.name !== 'Field' || ast.typeParams.length !== 2) {
      return false;
    }
    const [keyTag, valTag] = ast.typeParams;
    if (keyTag.kind !== 'u64') return false;
    if (valTag.kind !== 'struct' || FRAMEWORK_ADDR_SET.has(valTag.address) || BigInt(valTag.address) === 0n ||
        valTag.module !== 'skip_list' || valTag.name !== 'Node' || valTag.typeParams.length !== 1) {
      return false;
    }
    const tickTag = valTag.typeParams[0];
    const ok = tickTag.kind === 'struct' && tickTag.address === CETUS_ORIGINAL_PKG &&
      tickTag.module === 'tick' && tickTag.name === 'Tick' && tickTag.typeParams.length === 0;
    if (ok && VALID_CETUS_NODE_TYPES.size < 64) VALID_CETUS_NODE_TYPES.add(typeRepr);
    return ok;
  } catch {
    return false;
  }
}

function extractTickNodeParentOwner(rawObject) {
  const owner = (rawObject?.data && typeof rawObject.data === 'object' ? rawObject.data.owner : null) ?? rawObject?.owner;
  if (owner === 'Immutable') throw tickNodeError('tick node cannot be immutable');
  if (!owner || typeof owner !== 'object') return null;
  const kind = owner.kind ?? owner.__typename ?? null;
  // W69 R3: the only object-owned shape is `ObjectOwner` (sui_rpc normalized `{ kind, parentOwner }`, raw JSON-RPC
  // `{ ObjectOwner: id }`, raw GraphQL `ObjectOwner { address { address } }`); any other kind is refused.
  if ((kind !== null && kind !== 'ObjectOwner') ||
      owner.Shared !== undefined || owner.AddressOwner !== undefined || owner.ConsensusAddressOwner !== undefined) {
    throw tickNodeError('tick node is not an object-owned dynamic field');
  }
  const rawParent =
    (typeof owner.parentOwner === 'string' ? owner.parentOwner : null) ??
    (typeof owner.ObjectOwner === 'string' ? owner.ObjectOwner : null) ??
    (kind === 'ObjectOwner' && typeof owner.address?.address === 'string' ? owner.address.address : null);
  if (rawParent === undefined || rawParent === null) return null;
  try {
    return normalizeCanonicalSuiObjectId(String(rawParent), 'tick node parent owner');
  } catch {
    throw tickNodeError('tick node has an invalid parent owner');
  }
}

function optionScore(raw) { // skip_list `OptionU64 { is_none, v }` of a tick score (index + 443636)
  const option = unwrapFields(raw);
  if (!option || typeof option.is_none !== 'boolean') throw tickNodeError('tick node link is not an OptionU64');
  return option.is_none ? null : strictUint(option.v, 'tick node link', 0n, 2n * MAX_TICK_X64);
}

/**
 * One Cetus tick skip-list node (`dynamic_field::Field<u64, skip_list::Node<tick::Tick>>`) -> { objectId, parentOwner,
 * score, prev, next, nexts, tick }. Refused unless its Move type, dynamic-field key, owner, and tick math all agree.
 */
export function decodeCetusTickNode(rawObject) {
  const env = extractMoveObjectEnvelope(rawObject);
  if (!isCetusTickNodeType(env.type)) throw tickNodeError('not a Cetus tick dynamic-field Move type');
  const parentOwner = extractTickNodeParentOwner(rawObject);
  const node = unwrapFields(env.fields?.value);
  const tick = unwrapFields(node?.value);
  if (!tick || !Array.isArray(node.nexts) || node.nexts.length === 0 || node.nexts.length > 64) throw tickNodeError('not a tick skip-list node');
  const score = strictUint(node.score, 'tick node score', 0n, 2n * MAX_TICK_X64);
  let fieldName;
  try {
    fieldName = strictUint(env.fields?.name, 'tick node field name', 0n, 2n * MAX_TICK_X64);
  } catch {
    throw tickNodeError('tick node dynamic-field name is invalid');
  }
  if (fieldName !== score ||
      decodeSuiI32(tick.index, 'tick node index') + MAX_TICK_X64 !== score ||
      strictUint(tick.sqrt_price, 'tick node sqrt_price') !== cetusSqrtPriceAtTick(score - MAX_TICK_X64)) {
    throw tickNodeError('tick node does not match its score');
  }
  const nexts = node.nexts.map(optionScore);
  return Object.freeze({
    objectId: env.objectId,
    parentOwner,
    score,
    prev: optionScore(node.prev),
    next: nexts[0],
    nexts: Object.freeze(nexts.filter((v) => v !== null)),
    tick,
  });
}

/** A Cetus pool's tick skip list: the table id its nodes hang under, its entry scores and the current tick's score. */
export function decodeCetusTickTable(rawObject, expectedObjectId = null) {
  const fields = extractMoveObjectEnvelope(rawObject, { expectedObjectId }).fields;
  const table = unwrapFields(unwrapFields(fields?.tick_manager)?.ticks);
  const rawParent = typeof table?.id === 'string' ? table.id : unwrapFields(table?.id)?.id;
  let parent;
  try {
    parent = normalizeCanonicalSuiObjectId(rawParent, 'pool tick table id');
  } catch {
    throw tickNodeError('pool has no Cetus tick table');
  }
  if (!Array.isArray(table?.head) || table.head.length > 64) {
    throw tickNodeError('pool has no Cetus tick table');
  }
  return Object.freeze({
    parent,
    heads: Object.freeze(table.head.map(optionScore).filter((v) => v !== null)),
    score: decodeSuiI32(fields.current_tick_index, 'pool.current_tick_index') + MAX_TICK_X64,
  });
}

/**
 * Decodes an oriented Cetus pool as a quote leg that can never leave the price range its tick state is KNOWN for.
 * With no `tickNodes` that range is the current tick-spacing interval [lower, upper): initialized ticks sit only on
 * spacing multiples, so pool liquidity is constant inside it. Tick nodes read in the same batch extend it only by
 * positive proof: every node must derive under this pool's `tick_manager.ticks.id`, the node whose own link brackets
 * the current tick is the first tick crossed, each node's link names the next one, and the range ends at the first
 * linked tick whose node was not read (or disagrees). A missing row never counts as "no tick". Boundaries use exact
 * Cetus tick math; a leg with no room left in its range, a non-Cetus venue or a Q64.96 pool throws (route refused).
 */
export function decodeCetusClmmWithinKnownRange(rawObject, { aToB, venue = null, expectedObjectId = null, tickNodes = [] } = {}) {
  if (!Array.isArray(tickNodes)) throw tickNodeError('tickNodes must be an array');
  const pool = decodeClmmPoolSnapshot(rawObject, { venue, aToB, expectedObjectId });
  if (typeof aToB !== 'boolean' || pool.venue !== 'cetus' || pool.priceShift !== 64) {
    throw new SuiPoolSnapshotDecoderError('CLMM_TICK_RANGE_UNKNOWN', 'tick math is verified for Cetus Q64.64 pools only');
  }
  const { currentTickIndex: current, tickSpacing: spacing, sqrtPriceX64: price } = pool;
  const floor = current - (((current % spacing) + spacing) % spacing);
  const lower = floor < MIN_TICK_X64 ? MIN_TICK_X64 : floor;
  const upper = floor + spacing > MAX_TICK_X64 ? MAX_TICK_X64 : floor + spacing;
  if (price < cetusSqrtPriceAtTick(lower) || price > cetusSqrtPriceAtTick(upper)) {
    throw new SuiPoolSnapshotDecoderError('TICK_PRICE_INCONSISTENT', 'pool sqrt price lies outside its current tick range');
  }
  const env = extractMoveObjectEnvelope(rawObject, { expectedObjectId });
  const table = (tickNodes.length > 0 || env.fields?.tick_manager !== undefined)
    ? decodeCetusTickTable(rawObject, expectedObjectId)
    : null;
  for (const node of tickNodes) {
    if (!node || typeof node !== 'object' || typeof node.objectId !== 'string' || typeof node.score !== 'bigint' ||
        node.score < 0n || node.score > 2n * MAX_TICK_X64 || !table ||
        node.objectId !== cetusTickNodeId(table.parent, node.score) ||
        (node.parentOwner !== null && node.parentOwner !== undefined && node.parentOwner !== table.parent) ||
        decodeSuiI32(node.tick?.index, 'tick node index') + MAX_TICK_X64 !== node.score ||
        strictUint(node.tick?.sqrt_price, 'tick node sqrt_price') !== cetusSqrtPriceAtTick(node.score - MAX_TICK_X64)) {
      throw tickNodeError('tick node does not belong to pool tick table');
    }
  }
  const score = current + MAX_TICK_X64;
  const byScore = new Map(tickNodes.map((node) => [node.score, node]));
  const firsts = tickNodes.filter((node) => (aToB
    ? node.score <= score && (node.next === null || node.next > score)
    : node.score > score && (node.prev === null || node.prev <= score)));
  const ticks = [];
  let limit = aToB ? cetusSqrtPriceAtTick(lower) : cetusSqrtPriceAtTick(upper) - 1n;
  if (firsts.length === 1) {
    // b -> a with the price already ON the first tick: the swap crosses it at zero input, which this quote cannot model.
    if (!aToB && cetusSqrtPriceAtTick(firsts[0].score - MAX_TICK_X64) <= price) {
      throw new SuiPoolSnapshotDecoderError('CLMM_TICK_RANGE_UNKNOWN', 'price sits on an uncrossed tick');
    }
    for (let node = firsts[0]; ;) {
      ticks.push(node.tick);
      const beyond = aToB ? node.prev : node.next;
      const following = beyond === null ? null : byScore.get(beyond);
      if (following && (aToB ? beyond < node.score : beyond > node.score) && (aToB ? following.next : following.prev) === node.score) {
        node = following;
        continue;
      }
      // Ends on the first linked tick that was not read; at the end of the list, on the last known tick itself.
      limit = cetusSqrtPriceAtTick((beyond ?? node.score) - MAX_TICK_X64) - (aToB ? 0n : 1n);
      break;
    }
  }
  return decodeClmmPoolSnapshot(rawObject, { venue, aToB, expectedObjectId, ticks, sqrtPriceLimit: limit });
}

// -----------------------------------------------------------------------------
// 4. DeepBook V3 CLOB Pool + 0-bps Hot-Potato Flashloan Vault Decoder
// -----------------------------------------------------------------------------

function decodeDeepBookLevels(rawLevels, { lotSize, descending, priceScale, label }) {
  if (!Array.isArray(rawLevels) || rawLevels.length > MC_MAX_LEVELS) {
    throw new SuiPoolSnapshotDecoderError('INVALID_DEEPBOOK_LEVELS', `${label} must be an array with <= ${MC_MAX_LEVELS} levels`);
  }
  const out = [];
  let prevPrice = null;

  for (let i = 0; i < rawLevels.length; i += 1) {
    const lv = rawLevels[i];
    let priceQ64;
    let qty;

    if (Array.isArray(lv) && lv.length === 2) {
      const rawPrice = strictUint(lv[0], `${label}[${i}].price`, 1n, U128_MAX);
      priceQ64 = priceScale === 'float_1e9'
        ? (rawPrice << Q64_SHIFT) / DEEPBOOK_FLOAT_SCALING
        : rawPrice;
      qty = strictUint(lv[1], `${label}[${i}].qty`, 1n, U128_MAX);
    } else if (lv && typeof lv === 'object' && !Array.isArray(lv)) {
      const inner = unwrapFields(lv);
      const q64Pick = pickDefined(inner, ['priceQ64', 'price_q64']);
      const f1e9Pick = pickDefined(inner, ['priceFloat1e9', 'price_1e9']);
      const rawPick = pickDefined(inner, ['price']);
      if (q64Pick.found) {
        priceQ64 = strictUint(q64Pick.value, `${label}[${i}].${q64Pick.key}`, 1n, U128_MAX);
      } else if (f1e9Pick.found) {
        const raw1e9 = strictUint(f1e9Pick.value, `${label}[${i}].${f1e9Pick.key}`, 1n, U128_MAX);
        priceQ64 = (raw1e9 << Q64_SHIFT) / DEEPBOOK_FLOAT_SCALING;
      } else if (rawPick.found) {
        const rawP = strictUint(rawPick.value, `${label}[${i}].price`, 1n, U128_MAX);
        priceQ64 = priceScale === 'float_1e9'
          ? (rawP << Q64_SHIFT) / DEEPBOOK_FLOAT_SCALING
          : rawP;
      } else {
        throw new SuiPoolSnapshotDecoderError('MISSING_LEVEL_PRICE', `${label}[${i}] missing price`);
      }

      const qtyPick = pickDefined(inner, ['qty', 'quantity', 'size']);
      if (!qtyPick.found) {
        throw new SuiPoolSnapshotDecoderError('MISSING_LEVEL_QTY', `${label}[${i}] missing quantity`);
      }
      qty = strictUint(qtyPick.value, `${label}[${i}].${qtyPick.key}`, 1n, U128_MAX);
    } else {
      throw new SuiPoolSnapshotDecoderError('INVALID_DEEPBOOK_LEVELS', `${label}[${i}] must be [price, qty] or object`);
    }

    if (priceQ64 < 1n || priceQ64 > U128_MAX) {
      throw new SuiPoolSnapshotDecoderError('INVALID_LEVEL_PRICE', `${label}[${i}] converted Q64.64 price out of bounds`);
    }
    if (qty % lotSize !== 0n) {
      throw new SuiPoolSnapshotDecoderError('INVALID_LOT_ALIGNMENT', `${label}[${i}] qty is not a multiple of lot_size`);
    }
    if (prevPrice !== null) {
      const okOrder = descending ? priceQ64 < prevPrice : priceQ64 > prevPrice;
      if (!okOrder) {
        throw new SuiPoolSnapshotDecoderError(
          'UNORDERED_DEEPBOOK_LEVELS',
          `${label} must be strictly ${descending ? 'descending' : 'ascending'} in price`,
        );
      }
    }
    prevPrice = priceQ64;
    out.push(Object.freeze([priceQ64, qty]));
  }
  return out;
}

export function decodeDeepBookV3PoolSnapshot(rawObject, {
  sellBase = null,
  bids = null,
  asks = null,
  priceScale = 'q64',
  expectedObjectId = null,
  gasOverheadMist = 0n,
} = {}) {
  if (sellBase !== null && sellBase !== undefined && typeof sellBase !== 'boolean') {
    throw new SuiPoolSnapshotDecoderError('INVALID_DIRECTION', 'sellBase must be boolean or null');
  }
  if (priceScale !== 'q64' && priceScale !== 'float_1e9') {
    throw new SuiPoolSnapshotDecoderError('INVALID_PRICE_SCALE', 'priceScale must be "q64" or "float_1e9"');
  }

  const env = extractMoveObjectEnvelope(rawObject, { expectedObjectId });
  const rootFields = env.fields;
  const inner = unwrapFields(rootFields.inner) ?? rootFields;

  const pausePick = pickDefined(inner, ['is_pause', 'is_paused', 'paused']);
  if (pausePick.found && strictBool(pausePick.value, `deepbook.${pausePick.key}`)) {
    throw new SuiPoolSnapshotDecoderError('POOL_PAUSED', 'DeepBook V3 pool is paused');
  }
  const flashEnabledPick = pickDefined(inner, ['flash_loan_enabled', 'flashloan_enabled']);
  const flashLoanEnabled = flashEnabledPick.found ? strictBool(flashEnabledPick.value, `deepbook.${flashEnabledPick.key}`) : true;

  const book = unwrapFields(inner.book) ?? inner;
  const lotPick = pickDefined(book, ['lot_size', 'lotSize']);
  const minPick = pickDefined(book, ['min_size', 'minSize']);
  if (!lotPick.found || !minPick.found) {
    throw new SuiPoolSnapshotDecoderError('MISSING_DEEPBOOK_BOOK_PARAMS', 'DeepBook V3 pool requires lot_size and min_size');
  }
  const lotSize = strictUint(lotPick.value, 'deepbook.lot_size', 1n, U128_MAX);
  const minSize = strictUint(minPick.value, 'deepbook.min_size', 1n, U128_MAX);
  if (minSize < lotSize || minSize % lotSize !== 0n) {
    throw new SuiPoolSnapshotDecoderError('INVALID_DEEPBOOK_BOOK_PARAMS', 'DeepBook V3 min_size must be a positive multiple of lot_size');
  }
  const tickPick = pickDefined(book, ['tick_size', 'tickSize']);
  const tickSize = tickPick.found ? strictUint(tickPick.value, 'deepbook.tick_size', 1n, U128_MAX) : null;

  // Resolve taker fee (ppm directly or DeepBook V3 1e9-scaled `trade_params.taker_fee`).
  const stateObj = unwrapFields(inner.state);
  const govObj = unwrapFields(stateObj?.governance);
  const tradeParams = unwrapFields(govObj?.trade_params) ?? unwrapFields(inner.trade_params);
  const takerPpmPick = pickDefined(inner, ['taker_fee_ppm', 'takerFeePpm']).found
    ? pickDefined(inner, ['taker_fee_ppm', 'takerFeePpm'])
    : pickDefined(tradeParams, ['taker_fee_ppm', 'takerFeePpm']);
  const taker1e9Pick = pickDefined(tradeParams, ['taker_fee', 'takerFee']).found
    ? pickDefined(tradeParams, ['taker_fee', 'takerFee'])
    : pickDefined(inner, ['taker_fee', 'takerFee']);

  let takerFeePpm;
  if (takerPpmPick.found) {
    takerFeePpm = strictUint(takerPpmPick.value, `deepbook.${takerPpmPick.key}`, 0n, FEE_PPM_DENOM - 1n);
  } else if (taker1e9Pick.found) {
    const raw1e9 = strictUint(taker1e9Pick.value, `deepbook.${taker1e9Pick.key}`, 0n, DEEPBOOK_FLOAT_SCALING - 1n);
    takerFeePpm = ceilDiv(raw1e9, 1_000n);
    if (takerFeePpm >= FEE_PPM_DENOM) {
      throw new SuiPoolSnapshotDecoderError('OUT_OF_RANGE', 'DeepBook V3 taker_fee exceeds 100%');
    }
  } else {
    throw new SuiPoolSnapshotDecoderError('MISSING_TAKER_FEE', 'DeepBook V3 pool missing taker_fee / taker_fee_ppm');
  }

  // Decode orderbook levels (bids descending, asks ascending).
  const rawBids = bids !== null && bids !== undefined ? bids : (book.bids ?? inner.bids ?? []);
  const rawAsks = asks !== null && asks !== undefined ? asks : (book.asks ?? inner.asks ?? []);
  const decodedBids = decodeDeepBookLevels(rawBids, { lotSize, descending: true, priceScale, label: 'deepbook.bids' });
  const decodedAsks = decodeDeepBookLevels(rawAsks, { lotSize, descending: false, priceScale, label: 'deepbook.asks' });

  // Decode DeepBook V3 Vault balances (0-bps hot-potato flashloan liquidity!).
  const vault = unwrapFields(inner.vault) ?? inner;
  const baseBalPick = pickDefined(vault, ['base_balance', 'baseBalance', 'base_vault', 'flash_loan_base_balance']);
  const quoteBalPick = pickDefined(vault, ['quote_balance', 'quoteBalance', 'quote_vault', 'flash_loan_quote_balance']);
  if (!baseBalPick.found || !quoteBalPick.found) {
    throw new SuiPoolSnapshotDecoderError('MISSING_FLASHLOAN_VAULT', 'DeepBook V3 pool requires vault base_balance and quote_balance');
  }
  const baseBalance = decodeMoveBalance(baseBalPick.value, `deepbook.${baseBalPick.key}`);
  const quoteBalance = decodeMoveBalance(quoteBalPick.value, `deepbook.${quoteBalPick.key}`);
  const deepBalPick = pickDefined(vault, ['deep_balance', 'deepBalance']);
  const deepBalance = deepBalPick.found ? decodeMoveBalance(deepBalPick.value, `deepbook.${deepBalPick.key}`) : 0n;

  const { coinTypeA: baseType, coinTypeB: quoteType } = parsePoolCoinTypes(env.type);

  const activeLevels = sellBase === true ? decodedBids : (sellBase === false ? decodedAsks : decodedBids);
  if (typeof sellBase === 'boolean') {
    // Contract verification against DeepBook V3 exact-BigInt pre-screener (throws on any malformed invariant).
    quoteDeepBookV3Clob(0n, { levels: activeLevels, sellBase, takerFeePpm, lotSize, minSize });
  }

  const baseLender = normalizeFlashloanLender({
    id: `deepbook_v3:${env.objectId}:base`,
    source: 'DEEPBOOK_V3',
    poolId: env.objectId,
    liquidity: baseBalance,
    feeBps: 0n,
    feePpm: 0n,
    enabled: flashLoanEnabled,
    gasOverheadMist,
  });
  const quoteLender = normalizeFlashloanLender({
    id: `deepbook_v3:${env.objectId}:quote`,
    source: 'DEEPBOOK_V3',
    poolId: env.objectId,
    liquidity: quoteBalance,
    feeBps: 0n,
    feePpm: 0n,
    enabled: flashLoanEnabled,
    gasOverheadMist,
  });

  return Object.freeze({
    schema: SCHEMA,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    kind: 'clob',
    venue: 'deepbook_v3',
    poolId: env.objectId,
    objectVersion: env.objectVersion,
    objectDigest: env.objectDigest,
    initialSharedVersion: env.initialSharedVersion,
    moveType: env.type,
    baseType,
    quoteType,
    ...(typeof sellBase === 'boolean' ? { sellBase } : {}),
    lotSize,
    minSize,
    ...(tickSize !== null ? { tickSize } : {}),
    takerFeePpm,
    levels: Object.freeze(activeLevels),
    bids: Object.freeze(decodedBids),
    asks: Object.freeze(decodedAsks),
    paused: false,
    flashLoanEnabled,
    vault: Object.freeze({
      baseBalance,
      quoteBalance,
      deepBalance,
    }),
    flashloanLenders: Object.freeze({
      base: baseLender,
      quote: quoteLender,
    }),
    sharedObjectRef: env.initialSharedVersion !== null
      ? Object.freeze([env.objectId, env.initialSharedVersion, true])
      : null,
  });
}

// -----------------------------------------------------------------------------
// 5. Flashloan Lender Decoder (`DEEPBOOK_V3`, `CETUS_FLASH_SWAP`, `BUCKET`, `SCALLOP`, `NAVI`)
// -----------------------------------------------------------------------------

function inferLenderSource(explicitSource, typeRepr) {
  if (explicitSource !== null && explicitSource !== undefined) {
    try {
      return normalizeFlashloanSource(explicitSource);
    } catch {
      throw new SuiPoolSnapshotDecoderError('UNSUPPORTED_LENDER', `Unsupported flashloan lender source "${explicitSource}"`);
    }
  }
  const lower = String(typeRepr ?? '').toLowerCase();
  if (lower.includes('deepbook')) return 'DEEPBOOK_V3';
  if (lower.includes('cetus')) return 'CETUS_FLASH_SWAP';
  if (lower.includes('bucket') || lower.includes('buck')) return 'BUCKET';
  if (lower.includes('scallop')) return 'SCALLOP';
  if (lower.includes('navi') || lower.includes('lending_core')) return 'NAVI';
  throw new SuiPoolSnapshotDecoderError('UNSUPPORTED_LENDER', 'Cannot infer flashloan lender source; pass explicit source option');
}

function assertLenderActive(fields, source) {
  const pauseKeys = ['is_pause', 'is_paused', 'paused', 'is_frozen', 'frozen'];
  for (const key of pauseKeys) {
    if (Object.hasOwn(fields, key) && fields[key] !== undefined && fields[key] !== null) {
      if (strictBool(fields[key], `${source}.${key}`)) {
        throw new SuiPoolSnapshotDecoderError(
          'LENDER_PAUSED_OR_DISABLED',
          `${source} reserve is paused/frozen (${key}=true)`,
        );
      }
    }
  }

  const enableKeys = [
    'borrowing_enabled',
    'borrow_enabled',
    'flash_loan_enabled',
    'flashloan_enabled',
    'enabled',
    'is_active',
    'unlocked',
  ];
  let sawAnyFlag = pauseKeys.some((k) => Object.hasOwn(fields, k) && fields[k] !== undefined && fields[k] !== null);
  for (const key of enableKeys) {
    if (Object.hasOwn(fields, key) && fields[key] !== undefined && fields[key] !== null) {
      sawAnyFlag = true;
      if (!strictBool(fields[key], `${source}.${key}`)) {
        throw new SuiPoolSnapshotDecoderError(
          'LENDER_PAUSED_OR_DISABLED',
          `${source} reserve borrowing/flashloan is disabled (${key}=false)`,
        );
      }
    }
  }

  if (source === 'CETUS_FLASH_SWAP' && !sawAnyFlag) {
    throw new SuiPoolSnapshotDecoderError(
      'MISSING_PAUSE_FLAG',
      'CETUS_FLASH_SWAP pool object must declare an explicit is_pause flag',
    );
  }
}

function decodeLenderFeePpm(fields, source) {
  const spec = SUI_FLASHLOAN_LENDERS[source];

  const ppmPick = pickDefined(fields, ['fee_ppm', 'feePpm', 'flash_loan_fee_ppm', 'pool_fee_ppm']);
  if (ppmPick.found) {
    return strictUint(ppmPick.value, `${source}.${ppmPick.key}`, 0n, FEE_PPM_DENOM - 1n);
  }

  const bpsPick = pickDefined(fields, ['fee_bps', 'feeBps', 'flash_loan_fee_bps', 'pool_fee_bps']);
  if (bpsPick.found) {
    return strictUint(bpsPick.value, `${source}.${bpsPick.key}`, 0n, BPS - 1n) * 100n;
  }

  // Scallop / Bucket rational fee representation: { fee_numerator, fee_denominator } or scalar flash_loan_fee (ppm)
  if (Object.hasOwn(fields, 'flash_loan_fee') && fields.flash_loan_fee !== undefined && fields.flash_loan_fee !== null &&
      typeof fields.flash_loan_fee !== 'object') {
    return strictUint(fields.flash_loan_fee, `${source}.flash_loan_fee`, 0n, FEE_PPM_DENOM - 1n);
  }
  const feeObj = unwrapFields(fields.flash_loan_fee) ?? fields;
  const numPick = pickDefined(feeObj, ['fee_numerator', 'numerator']);
  const denPick = pickDefined(feeObj, ['fee_denominator', 'denominator']);
  if (Object.hasOwn(fields, 'flash_loan_fee') && fields.flash_loan_fee !== undefined && fields.flash_loan_fee !== null &&
      !numPick.found && !denPick.found) {
    throw new SuiPoolSnapshotDecoderError('INVALID_LENDER_FEE', `${source}.flash_loan_fee object missing numerator/denominator`);
  }
  if (numPick.found || denPick.found) {
    if (!numPick.found || !denPick.found) {
      throw new SuiPoolSnapshotDecoderError('INVALID_LENDER_FEE', `${source} rational fee requires both numerator and denominator`);
    }
    const num = strictUint(numPick.value, `${source}.fee_numerator`, 0n, U128_MAX);
    const den = strictUint(denPick.value, `${source}.fee_denominator`, 1n, U128_MAX);
    const ppm = ceilDiv(num * FEE_PPM_DENOM, den);
    if (ppm >= FEE_PPM_DENOM) {
      throw new SuiPoolSnapshotDecoderError('OUT_OF_RANGE', `${source} fee exceeds 100%`);
    }
    return ppm;
  }

  // Cetus `fee_rate` / Bucket & NAVI `flash_loan_fee_rate` (native 1e6 ppm unless explicit `fee_scale` / `fee_denominator` given)
  const ratePick = pickDefined(fields, ['flash_loan_fee_rate', 'fee_rate', 'swap_fee_rate']);
  if (ratePick.found) {
    const scalePick = pickDefined(fields, ['fee_scale', 'fee_precision']);
    if (scalePick.found) {
      const rate = strictUint(ratePick.value, `${source}.${ratePick.key}`, 0n, U128_MAX);
      const scale = strictUint(scalePick.value, `${source}.${scalePick.key}`, 1n, U128_MAX);
      const ppm = ceilDiv(rate * FEE_PPM_DENOM, scale);
      if (ppm >= FEE_PPM_DENOM) {
        throw new SuiPoolSnapshotDecoderError('OUT_OF_RANGE', `${source} fee exceeds 100%`);
      }
      return ppm;
    }
    return strictUint(ratePick.value, `${source}.${ratePick.key}`, 0n, FEE_PPM_DENOM - 1n);
  }

  if (spec.requiresExplicitPositiveFee) {
    throw new SuiPoolSnapshotDecoderError(
      'CETUS_FLASH_SWAP_FEE_REQUIRED',
      `${source} requires an explicit positive swap fee (fee_rate / fee_ppm / fee_bps > 0)`,
    );
  }
  return spec.defaultFeeBps !== null ? spec.defaultFeeBps * 100n : 0n;
}

function decodeLenderLiquidity(fields, source, side) {
  if (source === 'DEEPBOOK_V3') {
    const inner = unwrapFields(fields.inner) ?? fields;
    const vault = unwrapFields(inner.vault) ?? inner;
    const keys = side === 'quote'
      ? ['quote_balance', 'quoteBalance', 'quote_vault', 'flash_loan_quote_balance', 'available_liquidity']
      : ['base_balance', 'baseBalance', 'base_vault', 'flash_loan_base_balance', 'available_liquidity'];
    const pick = pickDefined(vault, keys);
    if (!pick.found) {
      throw new SuiPoolSnapshotDecoderError('MISSING_LENDER_LIQUIDITY', `DEEPBOOK_V3 ${side} vault balance missing`);
    }
    return decodeMoveBalance(pick.value, `DEEPBOOK_V3.${pick.key}`);
  }

  if (source === 'CETUS_FLASH_SWAP') {
    const keys = side === 'b' || side === 'quote'
      ? ['coin_b', 'coinB', 'balance_b', 'available_liquidity', 'reserve_balance']
      : ['coin_a', 'coinA', 'balance_a', 'available_liquidity', 'reserve_balance'];
    const pick = pickDefined(fields, keys);
    if (!pick.found) {
      throw new SuiPoolSnapshotDecoderError('MISSING_LENDER_LIQUIDITY', `CETUS_FLASH_SWAP ${side} coin reserve missing`);
    }
    return decodeMoveBalance(pick.value, `CETUS_FLASH_SWAP.${pick.key}`);
  }

  const sheet = unwrapFields(fields.balance_sheet);
  const pick = pickDefined(fields, [
    'available_liquidity',
    'available_amount',
    'flash_loan_available',
    'max_flash_loan',
    'cash',
    'reserve_balance',
    'balance',
  ]);
  if (pick.found) return decodeMoveBalance(pick.value, `${source}.${pick.key}`);
  const sheetPick = pickDefined(sheet, ['cash', 'available_liquidity', 'balance']);
  if (sheetPick.found) return decodeMoveBalance(sheetPick.value, `${source}.balance_sheet.${sheetPick.key}`);

  // Bucket cap-minus-supply fallback when explicit available_liquidity is absent.
  const maxMintPick = pickDefined(fields, ['max_mint_amount', 'mint_cap']);
  const supplyPick = pickDefined(fields, ['current_supply', 'total_supply', 'buck_supply']);
  if (maxMintPick.found && supplyPick.found) {
    const cap = decodeMoveBalance(maxMintPick.value, `${source}.${maxMintPick.key}`);
    const sup = decodeMoveBalance(supplyPick.value, `${source}.${supplyPick.key}`);
    return cap > sup ? cap - sup : 0n;
  }

  throw new SuiPoolSnapshotDecoderError('MISSING_LENDER_LIQUIDITY', `${source} reserve liquidity field missing`);
}

export function decodeFlashloanLenderSnapshot(rawObject, {
  source = null,
  side = 'base',
  expectedObjectId = null,
  gasOverheadMist = 0n,
  id = null,
} = {}) {
  const env = extractMoveObjectEnvelope(rawObject, { expectedObjectId });
  const rootFields = env.fields;
  const f = unwrapFields(rootFields.inner) ?? rootFields;
  const resolvedSource = inferLenderSource(source, env.type);

  // Check both root & nested config/status objects for pause/borrowing flags (fail-closed).
  assertLenderActive(f, resolvedSource);
  const cfgObj = unwrapFields(f.flash_loan_config) ?? unwrapFields(f.config);
  if (cfgObj && cfgObj !== f) {
    assertLenderActive(cfgObj, resolvedSource);
  }

  const liquidity = decodeLenderLiquidity(f, resolvedSource, side);
  const feePpm = decodeLenderFeePpm(cfgObj && pickDefined(cfgObj, ['fee_ppm', 'fee_bps', 'fee_rate', 'flash_loan_fee_rate', 'fee_numerator']).found ? cfgObj : f, resolvedSource);

  if (resolvedSource === 'CETUS_FLASH_SWAP' && feePpm <= 0n) {
    throw new SuiPoolSnapshotDecoderError(
      'CETUS_FLASH_SWAP_FEE_REQUIRED',
      'CETUS_FLASH_SWAP requires an explicit positive pool swap fee (> 0 ppm)',
    );
  }

  const minBorrowPick = pickDefined(f, ['min_borrow', 'min_borrow_amount', 'minBorrow']);
  const minBorrow = minBorrowPick.found ? strictUint(minBorrowPick.value, `${resolvedSource}.min_borrow`, 1n, U128_MAX) : 1n;

  const normalized = normalizeFlashloanLender({
    id: typeof id === 'string' && id.trim() ? id.trim() : `${resolvedSource.toLowerCase()}:${env.objectId}`,
    source: resolvedSource,
    poolId: env.objectId,
    liquidity,
    feePpm,
    minBorrow,
    enabled: true,
    gasOverheadMist,
  });

  return Object.freeze({
    ...normalized,
    schema: SCHEMA,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    objectVersion: env.objectVersion,
    objectDigest: env.objectDigest,
    initialSharedVersion: env.initialSharedVersion,
    moveType: env.type,
    sharedObjectRef: env.initialSharedVersion !== null
      ? Object.freeze([env.objectId, env.initialSharedVersion, true])
      : null,
  });
}

// -----------------------------------------------------------------------------
// 6. Unified Batch Market Snapshot Decoder (Pools + Lenders, Fail-Closed)
// -----------------------------------------------------------------------------

export function decodeSuiPoolSnapshot({
  clmmPools = [],
  deepbookPools = [],
  lenders = [],
  strict = false,
} = {}) {
  if (!Array.isArray(clmmPools) || !Array.isArray(deepbookPools) || !Array.isArray(lenders)) {
    throw new SuiPoolSnapshotDecoderError('INVALID_SNAPSHOT_BUNDLE', 'clmmPools, deepbookPools, and lenders must be arrays');
  }

  const decodedPools = [];
  const decodedLenders = [];
  const rejectedPools = [];
  const rejectedLenders = [];

  for (let i = 0; i < clmmPools.length; i += 1) {
    const entry = clmmPools[i];
    const rawObj = entry?.object ?? entry?.raw ?? entry;
    const opts = entry?.object || entry?.raw ? entry : {};
    try {
      decodedPools.push(decodeClmmPoolSnapshot(rawObj, opts));
    } catch (err) {
      if (strict) throw err;
      rejectedPools.push(Object.freeze({
        index: i,
        kind: 'clmm',
        code: err?.code ?? 'DECODE_FAILED',
        reason: redactUrl(err?.message ?? 'CLMM decode failed'),
      }));
    }
  }

  for (let i = 0; i < deepbookPools.length; i += 1) {
    const entry = deepbookPools[i];
    const rawObj = entry?.object ?? entry?.raw ?? entry;
    const opts = entry?.object || entry?.raw ? entry : {};
    try {
      const db = decodeDeepBookV3PoolSnapshot(rawObj, opts);
      decodedPools.push(db);
      if (opts.includeFlashloanLender === 'base' || opts.includeFlashloanLender === true) {
        if (db.flashLoanEnabled && db.vault.baseBalance > 0n) decodedLenders.push(db.flashloanLenders.base);
      } else if (opts.includeFlashloanLender === 'quote') {
        if (db.flashLoanEnabled && db.vault.quoteBalance > 0n) decodedLenders.push(db.flashloanLenders.quote);
      }
    } catch (err) {
      if (strict) throw err;
      rejectedPools.push(Object.freeze({
        index: i,
        kind: 'clob',
        code: err?.code ?? 'DECODE_FAILED',
        reason: redactUrl(err?.message ?? 'DeepBook V3 decode failed'),
      }));
    }
  }

  for (let i = 0; i < lenders.length; i += 1) {
    const entry = lenders[i];
    const rawObj = entry?.object ?? entry?.raw ?? entry;
    const opts = entry?.object || entry?.raw ? entry : {};
    try {
      decodedLenders.push(decodeFlashloanLenderSnapshot(rawObj, opts));
    } catch (err) {
      if (strict) throw err;
      rejectedLenders.push(Object.freeze({
        index: i,
        code: err?.code ?? 'DECODE_FAILED',
        reason: redactUrl(err?.message ?? 'Lender decode failed'),
      }));
    }
  }

  return Object.freeze({
    schema: SCHEMA,
    liveBroadcastCapable: LIVE_BROADCAST_CAPABLE,
    ok: decodedPools.length > 0 && decodedLenders.length > 0,
    pools: Object.freeze(decodedPools),
    lenders: Object.freeze(decodedLenders),
    rejectedPools: Object.freeze(rejectedPools),
    rejectedLenders: Object.freeze(rejectedLenders),
  });
}
