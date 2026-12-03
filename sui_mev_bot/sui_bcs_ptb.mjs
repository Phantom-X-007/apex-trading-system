/**
 * APEX Sui BCS `TransactionData` & Programmable Transaction Block serializer (Lane B, zero dependencies, Node 22).
 *
 * Exact Sui BCS layout (mirrors `sui-types` / `@mysten/sui/bcs`):
 *   TransactionData            enum   { V1(TransactionDataV1) = 0 }
 *   TransactionDataV1          struct { kind: TransactionKind, sender: SuiAddress, gas_data: GasData,
 *                                       expiration: TransactionExpiration }
 *   TransactionKind            enum   { ProgrammableTransaction(ProgrammableTransaction) = 0, ... }
 *   ProgrammableTransaction    struct { inputs: Vec<CallArg>, commands: Vec<Command> }
 *   CallArg                    enum   { Pure(Vec<u8>) = 0, Object(ObjectArg) = 1 }
 *   ObjectArg                  enum   { ImmOrOwnedObject(ObjectRef) = 0,
 *                                       SharedObject { id, initial_shared_version: u64, mutable: bool } = 1,
 *                                       Receiving(ObjectRef) = 2 }
 *   ObjectRef                  tuple  (ObjectID[32], SequenceNumber u64, ObjectDigest = Vec<u8> of 32 bytes)
 *   Command                    enum   { MoveCall = 0, TransferObjects = 1, SplitCoins = 2, MergeCoins = 3,
 *                                       Publish = 4 (never built or signed here), MakeMoveVec = 5,
 *                                       Upgrade = 6 (never built or signed here) }
 *   Argument                   enum   { GasCoin = 0, Input(u16) = 1, Result(u16) = 2, NestedResult(u16, u16) = 3 }
 *   TypeTag                    enum   { Bool = 0, U8 = 1, U64 = 2, U128 = 3, Address = 4, Signer = 5,
 *                                       Vector(TypeTag) = 6, Struct(StructTag) = 7, U16 = 8, U32 = 9, U256 = 10 }
 *   GasData                    struct { payment: Vec<ObjectRef>, owner: SuiAddress, price: u64, budget: u64 }
 *   TransactionExpiration      enum   { None = 0, Epoch(u64) = 1 }
 *
 * Every encoder validates its input and throws `SuiBcsError` (never echoing the offending value), and the strict
 * decoder rejects non-canonical ULEB128, unknown variants, `Publish` / `Upgrade` and trailing bytes, so the live
 * signer can re-derive exactly what it is about to sign.
 */

import { Buffer } from 'node:buffer';

export const SUI_BCS_SCHEMA = 'apex.sui_mev_bot.bcs_ptb.v1';

export const U8_MAX = 0xffn;
export const U16_MAX = 0xffffn;
export const U32_MAX = 0xffff_ffffn;
export const U64_MAX = (1n << 64n) - 1n;
export const U128_MAX = (1n << 128n) - 1n;
export const U256_MAX = (1n << 256n) - 1n;

/** Sui protocol limits used as hard ceilings (protocol config `max_tx_size_bytes`, `max_programmable_tx_commands`, ...). */
export const MAX_TX_BYTES = 128 * 1024;
export const MAX_PTB_COMMANDS = 1024;
export const MAX_PURE_ARGUMENT_BYTES = 16 * 1024;
export const MAX_TYPE_ARGUMENT_DEPTH = 16;
export const MAX_GAS_PAYMENT_OBJECTS = 256;
const MAX_SEQUENCE_LENGTH = 0x7fff_ffff;

export const TYPE_TAG_VARIANTS = Object.freeze({
  bool: 0, u8: 1, u64: 2, u128: 3, address: 4, signer: 5, vector: 6, struct: 7, u16: 8, u32: 9, u256: 10,
});
const TYPE_TAG_NAMES = Object.freeze(Object.fromEntries(Object.entries(TYPE_TAG_VARIANTS).map(([k, v]) => [v, k])));
export const COMMAND_VARIANTS = Object.freeze({
  MoveCall: 0, TransferObjects: 1, SplitCoins: 2, MergeCoins: 3, Publish: 4, MakeMoveVec: 5, Upgrade: 6,
});
export const ARGUMENT_VARIANTS = Object.freeze({ GasCoin: 0, Input: 1, Result: 2, NestedResult: 3 });

const BASE58_ALPHABET = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
const BASE58_INDEX = new Map([...BASE58_ALPHABET].map((char, index) => [char, BigInt(index)]));
const IDENTIFIER_RE = /^(?:[A-Za-z][A-Za-z0-9_]*|_[A-Za-z0-9_]+)$/;
const ADDRESS_RE = /^0x[0-9a-fA-F]{1,64}$/;
const DECIMAL_RE = /^(?:0|[1-9][0-9]{0,77})$/;
const HEX_BYTES_RE = /^(?:0x)?((?:[0-9a-fA-F]{2})*)$/;
const PRIMITIVE_TYPES = new Set(['bool', 'u8', 'u16', 'u32', 'u64', 'u128', 'u256', 'address', 'signer']);

export class SuiBcsError extends Error {
  constructor(code, message = code) {
    super(`[${code}] ${message}`);
    this.name = 'SuiBcsError';
    this.code = code;
  }
}

function fail(code, message) {
  throw new SuiBcsError(code, message);
}

// -----------------------------------------------------------------------------------------------------------------
// Base58 (Bitcoin alphabet) — object & transaction digests
// -----------------------------------------------------------------------------------------------------------------

export function toBase58(bytes) {
  const data = toBytes(bytes, 'base58 input');
  let zeros = 0;
  while (zeros < data.length && data[zeros] === 0) zeros += 1;
  let value = 0n;
  for (const byte of data) value = (value << 8n) | BigInt(byte);
  let out = '';
  while (value > 0n) {
    out = BASE58_ALPHABET[Number(value % 58n)] + out;
    value /= 58n;
  }
  return '1'.repeat(zeros) + out;
}

export function fromBase58(text) {
  if (typeof text !== 'string' || text.length === 0 || text.length > 128) fail('INVALID_BASE58', 'base58 text required');
  let value = 0n;
  for (const char of text) {
    const digit = BASE58_INDEX.get(char);
    if (digit === undefined) fail('INVALID_BASE58', 'invalid base58 character');
    value = value * 58n + digit;
  }
  let zeros = 0;
  while (zeros < text.length && text[zeros] === '1') zeros += 1;
  let hex = value === 0n ? '' : value.toString(16);
  if (hex.length % 2) hex = `0${hex}`;
  return Buffer.concat([Buffer.alloc(zeros), Buffer.from(hex, 'hex')]);
}

// -----------------------------------------------------------------------------------------------------------------
// Primitive encoders
// -----------------------------------------------------------------------------------------------------------------

export function toBytes(value, label = 'bytes') {
  if (Buffer.isBuffer(value)) return value;
  if (value instanceof Uint8Array) return Buffer.from(value.buffer, value.byteOffset, value.byteLength);
  if (Array.isArray(value) && value.every((b) => Number.isInteger(b) && b >= 0 && b <= 255)) return Buffer.from(value);
  return fail('INVALID_BYTES', `${label} must be bytes`);
}

/** Strict unsigned integer (bigint, safe integer, or canonical decimal string) bounded to [min, max]. */
export function toUint(value, label, max, min = 0n) {
  let n;
  if (typeof value === 'bigint') n = value;
  else if (typeof value === 'number' && Number.isSafeInteger(value) && value >= 0) n = BigInt(value);
  else if (typeof value === 'string' && DECIMAL_RE.test(value)) n = BigInt(value);
  else fail('INVALID_UINT', `${label} must be an unsigned integer`);
  if (n < min || n > max) fail('UINT_OUT_OF_RANGE', `${label} out of range`);
  return n;
}

export function uleb128(value) {
  let n = toUint(value, 'uleb128', U32_MAX);
  const out = [];
  do {
    let byte = Number(n & 0x7fn);
    n >>= 7n;
    if (n > 0n) byte |= 0x80;
    out.push(byte);
  } while (n > 0n);
  return Buffer.from(out);
}

function uintLe(value, label, bytes, max) {
  let n = toUint(value, label, max);
  const out = Buffer.alloc(bytes);
  for (let i = 0; i < bytes; i += 1) {
    out[i] = Number(n & 0xffn);
    n >>= 8n;
  }
  return out;
}

export const u8 = (value) => uintLe(value, 'u8', 1, U8_MAX);
export const u16 = (value) => uintLe(value, 'u16', 2, U16_MAX);
export const u32 = (value) => uintLe(value, 'u32', 4, U32_MAX);
export const u64 = (value) => uintLe(value, 'u64', 8, U64_MAX);
export const u128 = (value) => uintLe(value, 'u128', 16, U128_MAX);
export const u256 = (value) => uintLe(value, 'u256', 32, U256_MAX);

export function bool(value) {
  if (typeof value !== 'boolean') fail('INVALID_BOOL', 'bool must be a boolean');
  return Buffer.from([value ? 1 : 0]);
}

/** Length-prefixed byte vector (`vector<u8>`). */
export function bytes(value, maxLength = MAX_SEQUENCE_LENGTH) {
  const data = toBytes(value);
  if (data.length > maxLength) fail('BYTES_TOO_LONG', 'byte vector exceeds its limit');
  return Buffer.concat([uleb128(data.length), data]);
}

export function vector(items, encodeItem, maxLength = MAX_SEQUENCE_LENGTH) {
  if (!Array.isArray(items)) fail('INVALID_VECTOR', 'vector must be an array');
  if (items.length > maxLength) fail('VECTOR_TOO_LONG', 'vector exceeds its limit');
  return Buffer.concat([uleb128(items.length), ...items.map((item, index) => encodeItem(item, index))]);
}

export function option(value, encodeItem) {
  return value === null || value === undefined ? Buffer.from([0]) : Buffer.concat([Buffer.from([1]), encodeItem(value)]);
}

export function string(value) {
  if (typeof value !== 'string') fail('INVALID_STRING', 'string required');
  const data = Buffer.from(value, 'utf8');
  if (data.toString('utf8') !== value) fail('INVALID_STRING', 'string is not valid UTF-8');
  return bytes(data);
}

/** Canonical `0x` + 64 lowercase hex Sui address / object id. */
export function normalizeSuiAddress(value) {
  if (typeof value !== 'string' || !ADDRESS_RE.test(value.trim())) fail('INVALID_ADDRESS', 'invalid Sui address');
  return `0x${value.trim().slice(2).toLowerCase().padStart(64, '0')}`;
}

export function suiAddress(value) {
  return Buffer.from(normalizeSuiAddress(value).slice(2), 'hex');
}

/** 32-byte digest from base58 (or raw bytes). */
export function digestBytes(value) {
  const data = typeof value === 'string' ? fromBase58(value) : toBytes(value, 'digest');
  if (data.length !== 32) fail('INVALID_DIGEST', 'digest must be 32 bytes');
  return Buffer.from(data);
}

/** ObjectDigest is serialized as `Vec<u8>` (ULEB length 0x20 + 32 bytes). */
export function objectDigest(value) {
  return bytes(digestBytes(value));
}

function identifier(value, label) {
  if (typeof value !== 'string' || value.length > 128 || !IDENTIFIER_RE.test(value)) fail('INVALID_IDENTIFIER', `invalid Move ${label}`);
  return string(value);
}

// -----------------------------------------------------------------------------------------------------------------
// Move TypeTag parsing / encoding
// -----------------------------------------------------------------------------------------------------------------

/** Parse a Move type string (`u64`, `vector<u8>`, `0x2::sui::SUI`, `0x..::pool::Pool<A, B>`) into a type AST. */
export function parseTypeTag(input) {
  if (typeof input !== 'string' || input.length === 0 || input.length > 4096) fail('INVALID_TYPE', 'invalid Move type');
  const source = input.trim();
  const token = /\s*(0x[0-9a-fA-F]+|[A-Za-z_][A-Za-z0-9_]*|::|<|>|,)/y;
  let position = 0;
  let next;
  const read = () => {
    token.lastIndex = position;
    const m = token.exec(source);
    next = m ? m[1] : undefined;
    if (m) position = token.lastIndex;
  };
  const take = (wanted) => {
    if (next === undefined || (wanted !== undefined && next !== wanted)) fail('INVALID_TYPE', 'malformed Move type');
    const current = next;
    read();
    return current;
  };
  const parse = (depth) => {
    if (depth > MAX_TYPE_ARGUMENT_DEPTH) fail('TYPE_TOO_DEEP', 'Move type nesting too deep');
    const head = take();
    if (PRIMITIVE_TYPES.has(head)) return Object.freeze({ kind: head });
    if (head === 'vector') {
      take('<');
      const element = parse(depth + 1);
      take('>');
      return Object.freeze({ kind: 'vector', element });
    }
    if (!ADDRESS_RE.test(head)) fail('INVALID_TYPE', 'struct type must start with a 0x address');
    const address = normalizeSuiAddress(head);
    take('::');
    const module = take();
    take('::');
    const name = take();
    if (!IDENTIFIER_RE.test(module) || !IDENTIFIER_RE.test(name)) fail('INVALID_TYPE', 'invalid struct identifier');
    const typeParams = [];
    if (next === '<') {
      take('<');
      do {
        if (typeParams.length) take(',');
        typeParams.push(parse(depth + 1));
      } while (next === ',');
      take('>');
    }
    return Object.freeze({ kind: 'struct', address, module, name, typeParams: Object.freeze(typeParams) });
  };
  read();
  const ast = parse(0);
  if (next !== undefined || position !== source.length) fail('INVALID_TYPE', 'trailing characters in Move type');
  return ast;
}

export function encodeTypeTag(type) {
  const ast = typeof type === 'string' ? parseTypeTag(type) : type;
  if (!ast || typeof ast !== 'object' || !Object.hasOwn(TYPE_TAG_VARIANTS, ast.kind)) fail('INVALID_TYPE', 'invalid type AST');
  const tag = uleb128(TYPE_TAG_VARIANTS[ast.kind]);
  if (ast.kind === 'vector') return Buffer.concat([tag, encodeTypeTag(ast.element)]);
  if (ast.kind !== 'struct') return tag;
  return Buffer.concat([
    tag,
    suiAddress(ast.address),
    identifier(ast.module, 'module'),
    identifier(ast.name, 'struct name'),
    vector(ast.typeParams ?? [], (param) => encodeTypeTag(param)),
  ]);
}

/** Canonical type string with full 64-hex addresses (`0x..02::coin::Coin<0x..02::sui::SUI>`). */
export function formatTypeTag(type) {
  const ast = typeof type === 'string' ? parseTypeTag(type) : type;
  if (ast.kind === 'vector') return `vector<${formatTypeTag(ast.element)}>`;
  if (ast.kind !== 'struct') return ast.kind;
  const params = ast.typeParams?.length ? `<${ast.typeParams.map(formatTypeTag).join(', ')}>` : '';
  return `${ast.address}::${ast.module}::${ast.name}${params}`;
}

export function sameTypeTag(left, right) {
  try {
    return encodeTypeTag(left).equals(encodeTypeTag(right));
  } catch {
    return false;
  }
}

// -----------------------------------------------------------------------------------------------------------------
// Programmable transaction inputs, arguments & commands
// -----------------------------------------------------------------------------------------------------------------

function objectRef(ref, label = 'object ref') {
  if (!ref || typeof ref !== 'object') fail('INVALID_OBJECT_REF', `${label} required`);
  return Buffer.concat([
    suiAddress(ref.objectId ?? ref.coinObjectId ?? ref.address),
    u64(toUint(ref.version, `${label} version`, U64_MAX, 1n)),
    objectDigest(ref.digest),
  ]);
}

function hexBytes(value, label) {
  const m = typeof value === 'string' ? HEX_BYTES_RE.exec(value.trim()) : null;
  if (!m) fail('INVALID_PURE', `${label} must be hex bytes`);
  return Buffer.from(m[1], 'hex');
}

/** BCS value bytes of a `pure` input (before the `CallArg::Pure` length prefix). */
export function encodePureValue(input) {
  const { type, value } = input;
  switch (type) {
    case 'u8': return u8(value);
    case 'u16': return u16(value);
    case 'u32': return u32(value);
    case 'u64': return u64(value);
    case 'u128': return u128(value);
    case 'u256': return u256(value);
    case 'bool': return bool(value);
    case 'address': return suiAddress(value);
    case 'string': return string(value);
    case 'vector<u8>': return bytes(Buffer.isBuffer(value) || value instanceof Uint8Array ? value : hexBytes(value, 'vector<u8>'));
    case 'bcs': return Buffer.isBuffer(value) || value instanceof Uint8Array ? Buffer.from(value) : hexBytes(value, 'bcs');
    default: return fail('INVALID_PURE', 'unsupported pure input type');
  }
}

export function encodeCallArg(input) {
  if (!input || typeof input !== 'object') fail('INVALID_INPUT', 'PTB input must be an object');
  switch (input.kind) {
    case 'pure': {
      const value = encodePureValue(input);
      if (value.length > MAX_PURE_ARGUMENT_BYTES) fail('PURE_TOO_LARGE', 'pure argument exceeds 16 KiB');
      return Buffer.concat([uleb128(0), bytes(value)]);
    }
    case 'owned':
      return Buffer.concat([uleb128(1), uleb128(0), objectRef(input, 'owned object')]);
    case 'shared':
      if (typeof input.mutable !== 'boolean') fail('INVALID_INPUT', 'shared object mutability required');
      return Buffer.concat([
        uleb128(1), uleb128(1), suiAddress(input.objectId),
        u64(toUint(input.initialSharedVersion, 'initial shared version', U64_MAX, 1n)), bool(input.mutable),
      ]);
    case 'receiving':
      return Buffer.concat([uleb128(1), uleb128(2), objectRef(input, 'receiving object')]);
    default:
      return fail('INVALID_INPUT', 'unsupported PTB input kind');
  }
}

/** `{ gasCoin: true }` | 'GasCoin' | `{ input }` | `{ result }` | `{ result, index }` -> Argument bytes. */
export function encodeArgument(arg, commandIndex, inputCount) {
  if (arg === 'GasCoin' || arg === 'gas' || (arg && typeof arg === 'object' && arg.gasCoin === true && Object.keys(arg).length === 1)) {
    return uleb128(ARGUMENT_VARIANTS.GasCoin);
  }
  if (!arg || typeof arg !== 'object') fail('INVALID_ARGUMENT', 'PTB argument must be an object');
  const keys = Object.keys(arg);
  if (Object.hasOwn(arg, 'input')) {
    if (keys.length !== 1 || !Number.isInteger(arg.input) || arg.input < 0 || arg.input >= inputCount) {
      fail('INVALID_ARGUMENT', 'input reference out of range');
    }
    return Buffer.concat([uleb128(ARGUMENT_VARIANTS.Input), u16(arg.input)]);
  }
  if (!Object.hasOwn(arg, 'result') || !Number.isInteger(arg.result) || arg.result < 0 || arg.result >= commandIndex) {
    fail('INVALID_ARGUMENT', 'result reference must point to an earlier command');
  }
  if (Object.hasOwn(arg, 'index')) {
    if (keys.length !== 2 || !Number.isInteger(arg.index) || arg.index < 0) fail('INVALID_ARGUMENT', 'invalid nested result');
    return Buffer.concat([uleb128(ARGUMENT_VARIANTS.NestedResult), u16(arg.result), u16(arg.index)]);
  }
  if (keys.length !== 1) fail('INVALID_ARGUMENT', 'invalid result reference');
  return Buffer.concat([uleb128(ARGUMENT_VARIANTS.Result), u16(arg.result)]);
}

/** Splits `0xpkg::module::function` (or `{ package, module, function }`) into normalized parts. */
export function parseMoveTarget(command) {
  if (typeof command.target === 'string') {
    const parts = command.target.trim().split('::');
    if (parts.length !== 3) fail('INVALID_TARGET', 'Move call target must be pkg::module::function');
    return { package: normalizeSuiAddress(parts[0]), module: parts[1], function: parts[2] };
  }
  return { package: normalizeSuiAddress(command.package), module: command.module, function: command.function };
}

export function encodeCommand(command, index, inputCount) {
  if (!command || typeof command !== 'object') fail('INVALID_COMMAND', 'PTB command must be an object');
  const arg = (a) => encodeArgument(a, index, inputCount);
  const args = (list, label) => {
    if (!Array.isArray(list)) fail('INVALID_COMMAND', `${label} must be an array`);
    return vector(list, arg);
  };
  switch (command.kind) {
    case 'MoveCall': {
      const target = parseMoveTarget(command);
      const typeArgs = command.typeArgs ?? command.typeArguments ?? [];
      if (!Array.isArray(typeArgs)) fail('INVALID_COMMAND', 'typeArgs must be an array');
      return Buffer.concat([
        uleb128(COMMAND_VARIANTS.MoveCall), suiAddress(target.package), identifier(target.module, 'module'),
        identifier(target.function, 'function'), vector(typeArgs, (t) => encodeTypeTag(t)),
        args(command.args ?? command.arguments, 'MoveCall args'),
      ]);
    }
    case 'TransferObjects':
      if (!Array.isArray(command.objects) || command.objects.length === 0) fail('INVALID_COMMAND', 'TransferObjects needs objects');
      return Buffer.concat([uleb128(COMMAND_VARIANTS.TransferObjects), args(command.objects, 'objects'), arg(command.address)]);
    case 'SplitCoins':
      if (!Array.isArray(command.amounts) || command.amounts.length === 0) fail('INVALID_COMMAND', 'SplitCoins needs amounts');
      return Buffer.concat([uleb128(COMMAND_VARIANTS.SplitCoins), arg(command.coin), args(command.amounts, 'amounts')]);
    case 'MergeCoins':
      if (!Array.isArray(command.sources) || command.sources.length === 0) fail('INVALID_COMMAND', 'MergeCoins needs sources');
      return Buffer.concat([uleb128(COMMAND_VARIANTS.MergeCoins), arg(command.destination), args(command.sources, 'sources')]);
    case 'MakeMoveVec': {
      const elementType = command.type ?? command.elementType ?? null;
      if (!Array.isArray(command.elements)) fail('INVALID_COMMAND', 'MakeMoveVec needs elements');
      if (elementType === null && command.elements.length === 0) fail('INVALID_COMMAND', 'empty MakeMoveVec needs a type');
      return Buffer.concat([
        uleb128(COMMAND_VARIANTS.MakeMoveVec), option(elementType, (t) => encodeTypeTag(t)), args(command.elements, 'elements'),
      ]);
    }
    default:
      return fail('UNSUPPORTED_COMMAND', 'only MoveCall, TransferObjects, SplitCoins, MergeCoins and MakeMoveVec are built');
  }
}

/** `TransactionKind::ProgrammableTransaction` bytes (identical to `ptb_builder.encodePtb` for the same PTB). */
export function encodeTransactionKind(ptb) {
  if (!ptb || !Array.isArray(ptb.inputs) || !Array.isArray(ptb.commands)) fail('INVALID_PTB', 'PTB needs inputs and commands');
  if (ptb.commands.length === 0 || ptb.commands.length > MAX_PTB_COMMANDS) fail('INVALID_PTB', 'PTB must contain 1 to 1,024 commands');
  if (ptb.inputs.length > Number(U16_MAX)) fail('INVALID_PTB', 'too many PTB inputs');
  const inputCount = ptb.inputs.length;
  return Buffer.concat([
    uleb128(0),
    vector(ptb.inputs, encodeCallArg),
    vector(ptb.commands, (command, index) => encodeCommand(command, index, inputCount)),
  ]);
}

function encodeExpiration(expiration) {
  if (expiration === null || expiration === undefined || expiration === 'None' || expiration?.none === true) return uleb128(0);
  if (typeof expiration === 'object' && Object.hasOwn(expiration, 'epoch')) {
    return Buffer.concat([uleb128(1), u64(toUint(expiration.epoch, 'expiration epoch', U64_MAX))]);
  }
  return fail('INVALID_EXPIRATION', 'expiration must be None or { epoch }');
}

function encodeGasData(gasData, sender) {
  if (!gasData || typeof gasData !== 'object') fail('INVALID_GAS_DATA', 'gasData required');
  const payment = gasData.payment ?? [];
  if (!Array.isArray(payment) || payment.length > MAX_GAS_PAYMENT_OBJECTS) fail('INVALID_GAS_DATA', 'invalid gas payment');
  return Buffer.concat([
    vector(payment, (ref) => objectRef(ref, 'gas payment')),
    suiAddress(gasData.owner ?? sender),
    u64(toUint(gasData.price, 'gas price', U64_MAX, 1n)),
    u64(toUint(gasData.budget, 'gas budget', U64_MAX, 1n)),
  ]);
}

/**
 * `TransactionData::V1` BCS bytes. The kind comes from `kindBytes` (already-encoded `TransactionKind`, strictly
 * re-decoded first), `kind` / `ptb` ({ inputs, commands }).
 */
export function encodeTransactionData({ kindBytes = null, ptb = null, kind = null, sender, gasData, expiration = null } = {}) {
  let kindBuf;
  if (kindBytes !== null && kindBytes !== undefined) {
    kindBuf = typeof kindBytes === 'string' ? fromBase64Strict(kindBytes, 'kind bytes') : Buffer.from(toBytes(kindBytes, 'kind bytes'));
    decodeTransactionKind(kindBuf); // strict validation: well-formed PTB kind, no Publish / Upgrade, no trailing bytes
  } else {
    kindBuf = encodeTransactionKind(ptb ?? kind);
  }
  const out = Buffer.concat([uleb128(0), kindBuf, suiAddress(sender), encodeGasData(gasData, sender), encodeExpiration(expiration)]);
  if (out.length > MAX_TX_BYTES) fail('TX_TOO_LARGE', 'transaction exceeds 128 KiB');
  return out;
}

export function fromBase64Strict(text, label = 'base64') {
  if (typeof text !== 'string' || text.length === 0 || text.length % 4 !== 0 || !/^[A-Za-z0-9+/]+={0,2}$/.test(text)) {
    fail('INVALID_BASE64', `${label} must be canonical base64`);
  }
  const data = Buffer.from(text, 'base64');
  if (data.toString('base64') !== text) fail('INVALID_BASE64', `${label} must be canonical base64`);
  return data;
}

// -----------------------------------------------------------------------------------------------------------------
// Strict decoder (round-trip & pre-sign verification)
// -----------------------------------------------------------------------------------------------------------------

export class BcsReader {
  constructor(data) {
    this.data = Buffer.from(toBytes(data, 'BCS input'));
    this.offset = 0;
  }

  take(length) {
    if (!Number.isInteger(length) || length < 0 || this.offset + length > this.data.length) fail('BCS_EOF', 'unexpected end of BCS input');
    const out = this.data.subarray(this.offset, this.offset + length);
    this.offset += length;
    return out;
  }

  u8() { return this.take(1)[0]; }

  uintLe(length) {
    const raw = this.take(length);
    let n = 0n;
    for (let i = length - 1; i >= 0; i -= 1) n = (n << 8n) | BigInt(raw[i]);
    return n;
  }

  u16() { return Number(this.uintLe(2)); }
  u64() { return this.uintLe(8); }

  uleb128() {
    let result = 0n;
    let shift = 0n;
    for (let i = 0; i < 5; i += 1) {
      const byte = this.u8();
      result |= BigInt(byte & 0x7f) << shift;
      if ((byte & 0x80) === 0) {
        if (i > 0 && byte === 0) fail('BCS_NON_CANONICAL', 'non-canonical ULEB128');
        if (result > U32_MAX) fail('BCS_OVERFLOW', 'ULEB128 exceeds u32');
        return Number(result);
      }
      shift += 7n;
    }
    return fail('BCS_OVERFLOW', 'ULEB128 too long');
  }

  bool() {
    const byte = this.u8();
    if (byte > 1) fail('BCS_INVALID_BOOL', 'invalid BCS bool');
    return byte === 1;
  }

  bytes() { return Buffer.from(this.take(this.uleb128())); }

  vector(readItem) {
    const length = this.uleb128();
    if (length > this.data.length - this.offset) fail('BCS_EOF', 'vector longer than input');
    return Array.from({ length }, (_, index) => readItem(index));
  }

  option(readItem) {
    const tag = this.u8();
    if (tag === 0) return null;
    if (tag !== 1) fail('BCS_INVALID_OPTION', 'invalid option tag');
    return readItem();
  }

  string() {
    const data = this.bytes();
    const text = data.toString('utf8');
    if (!Buffer.from(text, 'utf8').equals(data)) fail('BCS_INVALID_STRING', 'invalid UTF-8 string');
    return text;
  }

  address() { return `0x${this.take(32).toString('hex')}`; }

  done() {
    if (this.offset !== this.data.length) fail('BCS_TRAILING_BYTES', 'trailing bytes after BCS value');
  }
}

function readTypeTag(reader, depth = 0) {
  if (depth > MAX_TYPE_ARGUMENT_DEPTH) fail('TYPE_TOO_DEEP', 'Move type nesting too deep');
  const kind = TYPE_TAG_NAMES[reader.uleb128()];
  if (kind === undefined) fail('BCS_UNKNOWN_VARIANT', 'unknown TypeTag variant');
  if (kind === 'vector') return { kind, element: readTypeTag(reader, depth + 1) };
  if (kind !== 'struct') return { kind };
  const address = reader.address();
  const module = reader.string();
  const name = reader.string();
  if (!IDENTIFIER_RE.test(module) || !IDENTIFIER_RE.test(name)) fail('INVALID_IDENTIFIER', 'invalid struct identifier');
  return { kind, address, module, name, typeParams: reader.vector(() => readTypeTag(reader, depth + 1)) };
}

function readObjectRef(reader) {
  const objectId = reader.address();
  const version = reader.u64().toString();
  const digest = reader.bytes();
  if (digest.length !== 32) fail('INVALID_DIGEST', 'object digest must be 32 bytes');
  return { objectId, version, digest: toBase58(digest) };
}

function readCallArg(reader) {
  const tag = reader.uleb128();
  if (tag === 0) return { kind: 'pure', bytes: reader.bytes().toString('hex') };
  if (tag !== 1) fail('BCS_UNKNOWN_VARIANT', 'unsupported CallArg variant');
  const objectTag = reader.uleb128();
  if (objectTag === 0) return { kind: 'owned', ...readObjectRef(reader) };
  if (objectTag === 1) {
    const objectId = reader.address();
    const initialSharedVersion = reader.u64().toString();
    const mutable = reader.bool();
    return { kind: 'shared', objectId, initialSharedVersion, mutable };
  }
  if (objectTag === 2) return { kind: 'receiving', ...readObjectRef(reader) };
  return fail('BCS_UNKNOWN_VARIANT', 'unsupported ObjectArg variant');
}

function readArgument(reader) {
  const tag = reader.uleb128();
  if (tag === 0) return { gasCoin: true };
  if (tag === 1) return { input: reader.u16() };
  if (tag === 2) return { result: reader.u16() };
  if (tag === 3) {
    const result = reader.u16();
    return { result, index: reader.u16() };
  }
  return fail('BCS_UNKNOWN_VARIANT', 'unknown Argument variant');
}

function readCommand(reader) {
  const tag = reader.uleb128();
  const args = () => reader.vector(() => readArgument(reader));
  switch (tag) {
    case COMMAND_VARIANTS.MoveCall: {
      const pkg = reader.address();
      const module = reader.string();
      const fn = reader.string();
      if (!IDENTIFIER_RE.test(module) || !IDENTIFIER_RE.test(fn)) fail('INVALID_IDENTIFIER', 'invalid Move call identifier');
      const typeArgs = reader.vector(() => formatTypeTag(readTypeTag(reader)));
      return { kind: 'MoveCall', target: `${pkg}::${module}::${fn}`, typeArgs, args: args() };
    }
    case COMMAND_VARIANTS.TransferObjects: {
      const objects = args();
      return { kind: 'TransferObjects', objects, address: readArgument(reader) };
    }
    case COMMAND_VARIANTS.SplitCoins: {
      const coin = readArgument(reader);
      return { kind: 'SplitCoins', coin, amounts: args() };
    }
    case COMMAND_VARIANTS.MergeCoins: {
      const destination = readArgument(reader);
      return { kind: 'MergeCoins', destination, sources: args() };
    }
    case COMMAND_VARIANTS.MakeMoveVec: {
      const type = reader.option(() => formatTypeTag(readTypeTag(reader)));
      return { kind: 'MakeMoveVec', type, elements: args() };
    }
    default:
      return fail('UNSUPPORTED_COMMAND', 'Publish / Upgrade / unknown commands are never signed');
  }
}

function readProgrammableKind(reader) {
  const tag = reader.uleb128();
  if (tag !== 0) fail('UNSUPPORTED_KIND', 'only ProgrammableTransaction kinds are supported');
  const inputs = reader.vector(() => readCallArg(reader));
  const commands = reader.vector(() => readCommand(reader));
  if (commands.length === 0 || commands.length > MAX_PTB_COMMANDS) fail('INVALID_PTB', 'PTB must contain 1 to 1,024 commands');
  commands.forEach((command, index) => {
    const refs = [];
    if (command.kind === 'MoveCall') refs.push(...command.args);
    else if (command.kind === 'TransferObjects') refs.push(...command.objects, command.address);
    else if (command.kind === 'SplitCoins') refs.push(command.coin, ...command.amounts);
    else if (command.kind === 'MergeCoins') refs.push(command.destination, ...command.sources);
    else if (command.kind === 'MakeMoveVec') refs.push(...command.elements);
    for (const ref of refs) {
      if (Object.hasOwn(ref, 'input') && ref.input >= inputs.length) fail('INVALID_ARGUMENT', 'input reference out of range');
      if (Object.hasOwn(ref, 'result') && ref.result >= index) fail('INVALID_ARGUMENT', 'result reference must point to an earlier command');
    }
  });
  return { kind: 'ProgrammableTransaction', inputs, commands };
}

export function decodeTransactionKind(data) {
  const reader = new BcsReader(data);
  const kind = readProgrammableKind(reader);
  reader.done();
  return kind;
}

export function decodeTransactionData(data) {
  const raw = typeof data === 'string' ? fromBase64Strict(data, 'transaction bytes') : data;
  const reader = new BcsReader(raw);
  if (reader.data.length > MAX_TX_BYTES) fail('TX_TOO_LARGE', 'transaction exceeds 128 KiB');
  if (reader.uleb128() !== 0) fail('BCS_UNKNOWN_VARIANT', 'only TransactionData::V1 is supported');
  const kindStart = reader.offset;
  const kind = readProgrammableKind(reader);
  const kindBytes = reader.data.subarray(kindStart, reader.offset);
  const sender = reader.address();
  const payment = reader.vector(() => readObjectRef(reader));
  const owner = reader.address();
  const price = reader.u64().toString();
  const budget = reader.u64().toString();
  const expirationTag = reader.uleb128();
  let expiration;
  if (expirationTag === 0) expiration = null;
  else if (expirationTag === 1) expiration = { epoch: reader.u64().toString() };
  else fail('BCS_UNKNOWN_VARIANT', 'unsupported TransactionExpiration variant');
  reader.done();
  return {
    version: 'V1',
    kind,
    kindBytesBase64: Buffer.from(kindBytes).toString('base64'),
    sender,
    gasData: { payment, owner, price, budget },
    expiration,
  };
}

/** Every argument a decoded command consumes, flattened (used by the pre-sign safety checks). */
export function commandArguments(command) {
  switch (command.kind) {
    case 'MoveCall': return [...command.args];
    case 'TransferObjects': return [...command.objects, command.address];
    case 'SplitCoins': return [command.coin, ...command.amounts];
    case 'MergeCoins': return [command.destination, ...command.sources];
    case 'MakeMoveVec': return [...command.elements];
    default: return [];
  }
}
