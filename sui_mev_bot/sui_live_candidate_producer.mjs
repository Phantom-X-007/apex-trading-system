/**
 * APEX Sui live candidate producer (Lane B, zero dependencies): owner-supplied route registry -> live on-chain object
 * state -> atomic flash-loan PTB candidate specs for `sui_keeper.mjs`.
 *
 * Every route is an atomic zero-capital PTB: DeepBook V3 flash borrow -> swap / LST conversion (Cetus, Turbos,
 * Aftermath, Bluefin, Momentum, DeepBook V3; haSUI / afSUI / vSUI / sSUI / stSUI) or a lending liquidation + unwind
 * (Suilend, NAVI, Scallop, ...) -> repay -> on-chain minimum-profit split -> sweep to the treasury.
 *
 * Per tick the producer reads the referenced objects through `rpc.multiGetObjects` (GraphQL `multiGetObjects`, or
 * `sui_multiGetObjects` on a private fullnode) and fails closed per route on: a missing object, an owner it cannot use
 * (shared objects take their `initialSharedVersion` from chain and are never invented; address-owned objects must belong
 * to the operator), an on-chain type that differs from the registry's declaration, a flash pool that is not a shared
 * `pool::Pool<Base, Quote>` of the declared assets, or a failed exact-BigInt state gate (e.g. LST redemption rate vs DEX
 * price, obligation borrow value vs liquidation threshold). It emits one candidate per borrow amount; the keeper then
 * compiles the PTB (`ptb_builder.mjs`), simulates it, keeps only net profit above gas + floor, and (armed) hands the winner
 * to the live signer, which dry-runs the exact signed bytes again. Disarmed, everything up to simulation runs as paper.
 *
 * Registry (`SUI_MEV_REGISTRY_FILE`, JSON, <= 1 MiB): { "schema": "apex.sui_mev_bot.route_registry.v1", "routes": [...] }
 */

import { lstatSync, readFileSync } from 'node:fs';

import { FRAMEWORK_CALL_ALLOWLIST } from './ptb_signer_seam.mjs';
import {
  normalizeSuiAddress, parseTypeTag, sameTypeTag, u128, u16, u256, u32, u8,
} from './sui_bcs_ptb.mjs';
import { MAX_OBJECTS_PER_QUERY, mapWithConcurrency } from './sui_rpc.mjs';

export const SUI_ROUTE_REGISTRY_SCHEMA = 'apex.sui_mev_bot.route_registry.v1';
export const SUI_CANDIDATE_PRODUCER_SCHEMA = 'apex.sui_mev_bot.live_candidate_producer.v1';
export const PRODUCER_VENUES = Object.freeze({
  flash: Object.freeze(['deepbook_v3']),
  dex: Object.freeze(['deepbook_v3', 'cetus', 'turbos', 'aftermath', 'bluefin', 'momentum']),
  lst: Object.freeze(['haedal', 'aftermath', 'volo', 'spring_sui', 'alphafi']),
  lending: Object.freeze(['suilend', 'navi', 'scallop', 'current', 'fluid_sui', 'bucket_v2']),
});
/** LST protocol -> token it mints (informational, for telemetry). */
export const LST_TOKENS = Object.freeze({ haedal: 'haSUI', aftermath: 'afSUI', volo: 'vSUI', spring_sui: 'sSUI', alphafi: 'stSUI' });

const SUI_TYPE = '0x2::sui::SUI';
const MAX_REGISTRY_BYTES = 1_048_576;
const MAX_ROUTES = 64;
const OBJECT_PAGE_CONCURRENCY = 8;
const MAX_AMOUNTS = 8;
const MAX_GATES = 8;
const MAX_CALLS = 16;
const MAX_ARGS = 32;
const MAX_TYPE_ARGS = 16;
const ROUTE_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$/;
const IDENT_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
const DECIMAL_RE = /^(?:0|[1-9][0-9]{0,77})$/;
const PATH_RE = /^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+){0,15}$/;
const BCS_HEX_RE = /^(?:[a-f0-9]{2}){1,8192}$/i;
const BPS = 10_000n;

export class SuiRegistryError extends Error {
  constructor(code, message = code) {
    super(`[${code}] ${message}`);
    this.name = 'SuiRegistryError';
    this.code = code;
  }
}

const bad = (message) => {
  throw new SuiRegistryError('INVALID_REGISTRY', message);
};

function plainObject(value, label) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) bad(`${label} must be an object`);
  return value;
}

function address(value, label) {
  try {
    return normalizeSuiAddress(String(value));
  } catch {
    return bad(`${label} must be a 0x Sui address`);
  }
}

function moveType(value, label) {
  if (typeof value !== 'string') bad(`${label} must be a Move type`);
  try {
    parseTypeTag(value);
  } catch {
    bad(`${label} is not a valid Move type`);
  }
  return value.trim();
}

function decimal(value, label, min = 0n, max = (1n << 64n) - 1n) {
  const text = typeof value === 'bigint' ? value.toString() : typeof value === 'number' && Number.isSafeInteger(value) ? String(value) : value;
  if (typeof text !== 'string' || !DECIMAL_RE.test(text)) bad(`${label} must be a non-negative integer`);
  const n = BigInt(text);
  if (n < min || n > max) bad(`${label} is out of range`);
  return n.toString();
}

function moveTarget(value, label, packages) {
  if (typeof value !== 'string') bad(`${label} must be pkg::module::function`);
  const parts = value.trim().split('::');
  if (parts.length !== 3 || !IDENT_RE.test(parts[1]) || !IDENT_RE.test(parts[2])) bad(`${label} must be pkg::module::function`);
  const pkg = address(parts[0], `${label} package`);
  const target = `${pkg}::${parts[1]}::${parts[2]}`;
  if (['0x1', '0x2', '0x3'].map(normalizeSuiAddress).includes(pkg)) {
    if (!FRAMEWORK_CALL_ALLOWLIST.has(target)) bad(`${label} calls a framework function the live signer refuses`);
  } else {
    packages.add(pkg);
  }
  return target;
}

function pureArg(raw, label) {
  const type = raw.pure;
  switch (type) {
    case 'u64': return { kind: 'pure', type: 'u64', value: decimal(raw.value, `${label}.value`) };
    case 'address': return { kind: 'pure', type: 'address', value: address(raw.value, `${label}.value`) };
    case 'bool':
      if (typeof raw.value !== 'boolean') bad(`${label}.value must be a boolean`);
      return { kind: 'pure', type: 'bool', value: raw.value };
    case 'bcs':
      if (typeof raw.value !== 'string' || !BCS_HEX_RE.test(raw.value)) bad(`${label}.value must be BCS hex`);
      return { kind: 'pure', type: 'bcs', value: raw.value.toLowerCase() };
    case 'u8': return { kind: 'pure', type: 'bcs', value: u8(decimal(raw.value, `${label}.value`, 0n, 0xffn)).toString('hex') };
    case 'u16': return { kind: 'pure', type: 'bcs', value: u16(decimal(raw.value, `${label}.value`, 0n, 0xffffn)).toString('hex') };
    case 'u32': return { kind: 'pure', type: 'bcs', value: u32(decimal(raw.value, `${label}.value`, 0n, 0xffff_ffffn)).toString('hex') };
    case 'u128': return { kind: 'pure', type: 'bcs', value: u128(decimal(raw.value, `${label}.value`, 0n, (1n << 128n) - 1n)).toString('hex') };
    case 'u256': return { kind: 'pure', type: 'bcs', value: u256(decimal(raw.value, `${label}.value`, 0n, (1n << 256n) - 1n)).toString('hex') };
    default: return bad(`${label}.pure has an unsupported type`);
  }
}

function normalizeStage(raw, label, ctx) {
  const stage = plainObject(raw, label);
  const inputType = moveType(stage.inputType, `${label}.inputType`);
  const outputType = moveType(stage.outputType, `${label}.outputType`);
  if (!Array.isArray(stage.calls) || stage.calls.length === 0 || stage.calls.length > MAX_CALLS) bad(`${label}.calls must hold 1..${MAX_CALLS} calls`);
  let usesCoin = false;
  const calls = stage.calls.map((rawCall, callIndex) => {
    const call = plainObject(rawCall, `${label}.calls[${callIndex}]`);
    const target = moveTarget(call.target, `${label}.calls[${callIndex}].target`, ctx.packages);
    const typeArgs = call.typeArgs ?? [];
    if (!Array.isArray(typeArgs) || typeArgs.length > MAX_TYPE_ARGS) bad(`${label}.calls[${callIndex}].typeArgs is invalid`);
    if (!Array.isArray(call.args) || call.args.length > MAX_ARGS) bad(`${label}.calls[${callIndex}].args is invalid`);
    const args = call.args.map((arg, argIndex) => {
      const where = `${label}.calls[${callIndex}].args[${argIndex}]`;
      if (arg === '$coin') {
        usesCoin = true;
        return '$coin';
      }
      const spec = plainObject(arg, where);
      if (Object.hasOwn(spec, 'call')) {
        if (!Number.isInteger(spec.call) || spec.call < 0 || spec.call >= callIndex) bad(`${where}.call must reference an earlier call`);
        if (spec.index !== undefined && (!Number.isInteger(spec.index) || spec.index < 0 || spec.index > 65_535)) bad(`${where}.index is invalid`);
        return spec.index === undefined ? { call: spec.call } : { call: spec.call, index: spec.index };
      }
      if (Object.hasOwn(spec, 'object')) {
        const objectId = address(spec.object, `${where}.object`);
        if (spec.mutable !== undefined && typeof spec.mutable !== 'boolean') bad(`${where}.mutable must be a boolean`);
        const mutable = spec.mutable !== false;
        ctx.objectRefs.set(objectId, { mutable: (ctx.objectRefs.get(objectId)?.mutable ?? false) || mutable });
        return { object: objectId };
      }
      if (Object.hasOwn(spec, 'pure')) return pureArg(spec, where);
      return bad(`${where} must be "$coin", { call }, { object } or { pure }`);
    });
    return { target, typeArgs: typeArgs.map((t, i) => moveType(t, `${label}.calls[${callIndex}].typeArgs[${i}]`)), args };
  });
  if (!usesCoin) bad(`${label} never uses its input "$coin"`);
  let output;
  if (stage.output !== undefined) {
    const out = plainObject(stage.output, `${label}.output`);
    if (!Number.isInteger(out.call) || out.call < 0 || out.call >= calls.length) bad(`${label}.output.call is invalid`);
    if (out.index !== undefined && (!Number.isInteger(out.index) || out.index < 0 || out.index > 65_535)) bad(`${label}.output.index is invalid`);
    output = out.index === undefined ? { call: out.call } : { call: out.call, index: out.index };
  }
  return { inputType, outputType, calls, ...(output ? { output } : {}) };
}

function normalizeField(raw, label, ctx) {
  const field = plainObject(raw, label);
  if (Object.hasOwn(field, 'value')) return { value: decimal(field.value, `${label}.value`, 0n, (1n << 256n) - 1n) };
  const objectId = address(field.object, `${label}.object`);
  if (typeof field.path !== 'string' || !PATH_RE.test(field.path)) bad(`${label}.path must be a dotted field path`);
  if (field.square !== undefined && typeof field.square !== 'boolean') bad(`${label}.square must be a boolean`);
  ctx.gateObjectIds.add(objectId);
  return { object: objectId, path: field.path, square: field.square === true };
}

function normalizeOperand(raw, label, ctx) {
  const operand = plainObject(raw, label);
  if (Object.hasOwn(operand, 'num')) {
    return {
      num: normalizeField(operand.num, `${label}.num`, ctx),
      den: operand.den === undefined ? { value: '1' } : normalizeField(operand.den, `${label}.den`, ctx),
    };
  }
  return { num: normalizeField(operand, label, ctx), den: { value: '1' } };
}

function normalizeRoute(raw, index, seen) {
  const label = `routes[${index}]`;
  const route = plainObject(raw, label);
  if (typeof route.id !== 'string' || !ROUTE_ID_RE.test(route.id)) bad(`${label}.id is invalid`);
  if (seen.has(route.id)) bad(`${label}.id is duplicated`);
  seen.add(route.id);
  const kind = route.kind;
  if (kind !== 'lst' && kind !== 'lending') bad(`${label}.kind must be "lst" or "lending"`);
  if (route.enabled !== undefined && typeof route.enabled !== 'boolean') bad(`${label}.enabled must be a boolean`);
  const ctx = { packages: new Set(), objectRefs: new Map(), gateObjectIds: new Set() };

  const flashRaw = plainObject(route.flash, `${label}.flash`);
  if ((flashRaw.venue ?? 'deepbook_v3') !== 'deepbook_v3') bad(`${label}.flash.venue must be deepbook_v3`);
  if (flashRaw.side !== 'base' && flashRaw.side !== 'quote') bad(`${label}.flash.side must be base or quote`);
  if (!Array.isArray(flashRaw.amounts) || flashRaw.amounts.length === 0 || flashRaw.amounts.length > MAX_AMOUNTS) {
    bad(`${label}.flash.amounts must hold 1..${MAX_AMOUNTS} borrow sizes`);
  }
  const flash = {
    venue: 'deepbook_v3',
    packageId: address(flashRaw.packageId, `${label}.flash.packageId`),
    poolId: address(flashRaw.poolId, `${label}.flash.poolId`),
    baseType: moveType(flashRaw.baseType, `${label}.flash.baseType`),
    quoteType: moveType(flashRaw.quoteType, `${label}.flash.quoteType`),
    side: flashRaw.side,
    amounts: [...new Set(flashRaw.amounts.map((a, i) => decimal(a, `${label}.flash.amounts[${i}]`, 1n)))],
  };
  if (sameTypeTag(flash.baseType, flash.quoteType)) bad(`${label}.flash base and quote types must differ`);
  ctx.packages.add(flash.packageId);
  ctx.objectRefs.set(flash.poolId, { mutable: true });

  let protocol;
  let plan;
  const stagesRaw = plainObject(route.stages, `${label}.stages`);
  if (kind === 'lst') {
    if (!PRODUCER_VENUES.lst.includes(route.protocol)) bad(`${label}.protocol is not a supported LST`);
    if (!PRODUCER_VENUES.dex.includes(route.dex)) bad(`${label}.dex is not a supported DEX`);
    if (route.direction !== 'discount' && route.direction !== 'premium') bad(`${label}.direction must be discount or premium`);
    protocol = route.protocol;
    plan = {
      protocol,
      dex: route.dex,
      direction: route.direction,
      swap: normalizeStage(stagesRaw.swap, `${label}.stages.swap`, ctx),
      conversion: normalizeStage(stagesRaw.conversion, `${label}.stages.conversion`, ctx),
    };
  } else {
    if (!PRODUCER_VENUES.lending.includes(route.protocol)) bad(`${label}.protocol is not a supported lender`);
    const action = route.action ?? 'liquidation';
    if (action !== 'liquidation' && !(route.protocol === 'bucket_v2' && action === 'psm')) bad(`${label}.action is invalid`);
    if (!Array.isArray(stagesRaw.unwind) || stagesRaw.unwind.length === 0 || stagesRaw.unwind.length > 3) bad(`${label}.stages.unwind must hold 1..3 stages`);
    protocol = route.protocol;
    plan = {
      protocol,
      action,
      liquidation: normalizeStage(stagesRaw.liquidation, `${label}.stages.liquidation`, ctx),
      unwind: stagesRaw.unwind.map((stage, i) => normalizeStage(stage, `${label}.stages.unwind[${i}]`, ctx)),
    };
  }

  const profitType = flash.side === 'base' ? flash.baseType : flash.quoteType;
  let valuation = null;
  if (route.valuation !== undefined) {
    const v = plainObject(route.valuation, `${label}.valuation`);
    valuation = { numerator: decimal(v.numerator, `${label}.valuation.numerator`, 1n), denominator: decimal(v.denominator, `${label}.valuation.denominator`, 1n) };
  }
  if (!sameTypeTag(profitType, SUI_TYPE) && !valuation) bad(`${label}.valuation is required when the profit asset is not SUI`);

  const objectTypes = new Map();
  if (route.objectTypes !== undefined) {
    for (const [id, type] of Object.entries(plainObject(route.objectTypes, `${label}.objectTypes`))) {
      objectTypes.set(address(id, `${label}.objectTypes key`), moveType(type, `${label}.objectTypes value`));
    }
  }
  const gatesRaw = route.gates ?? [];
  if (!Array.isArray(gatesRaw) || gatesRaw.length > MAX_GATES) bad(`${label}.gates must hold at most ${MAX_GATES} gates`);
  const gates = gatesRaw.map((rawGate, i) => {
    const gate = plainObject(rawGate, `${label}.gates[${i}]`);
    if (!['gt', 'gte', 'lt', 'lte'].includes(gate.op)) bad(`${label}.gates[${i}].op must be gt, gte, lt or lte`);
    return {
      left: normalizeOperand(gate.left, `${label}.gates[${i}].left`, ctx),
      op: gate.op,
      right: normalizeOperand(gate.right, `${label}.gates[${i}].right`, ctx),
      marginBps: gate.marginBps === undefined ? '0' : decimal(gate.marginBps, `${label}.gates[${i}].marginBps`, 0n, 9_999n),
    };
  });

  return Object.freeze({
    id: route.id,
    kind,
    enabled: route.enabled !== false,
    protocol,
    lstToken: kind === 'lst' ? LST_TOKENS[protocol] ?? null : null,
    flash: Object.freeze(flash),
    plan: Object.freeze(plan),
    minProfitUnits: decimal(route.minProfitUnits, `${label}.minProfitUnits`, 1n),
    valuation,
    objectTypes,
    gates: Object.freeze(gates),
    objectRefs: ctx.objectRefs,
    gateObjectIds: ctx.gateObjectIds,
    packages: ctx.packages,
  });
}

/** Strictly validate a parsed route registry. Throws `SuiRegistryError` (field labels only, never values). */
export function validateSuiRouteRegistry(raw) {
  const registry = plainObject(raw, 'registry');
  if (registry.schema !== SUI_ROUTE_REGISTRY_SCHEMA) bad(`registry.schema must be ${SUI_ROUTE_REGISTRY_SCHEMA}`);
  if (!Array.isArray(registry.routes) || registry.routes.length > MAX_ROUTES) bad(`registry.routes must hold at most ${MAX_ROUTES} routes`);
  const seen = new Set();
  const routes = registry.routes.map((route, i) => normalizeRoute(route, i, seen));
  const packages = new Set();
  for (const route of routes) for (const pkg of route.packages) packages.add(pkg);
  return Object.freeze({ schema: SUI_ROUTE_REGISTRY_SCHEMA, routes: Object.freeze(routes), packages });
}

/** Load the registry from `SUI_MEV_REGISTRY_FILE` (a regular JSON file <= 1 MiB) or an inline JSON string. */
export function loadSuiRouteRegistry({ file = null, json = null, readFile = readFileSync, lstat = lstatSync } = {}) {
  let text;
  if (file) {
    let info;
    try {
      info = lstat(file);
    } catch {
      throw new SuiRegistryError('REGISTRY_UNREADABLE', 'SUI_MEV_REGISTRY_FILE cannot be read');
    }
    if (!info.isFile() || info.size > MAX_REGISTRY_BYTES) throw new SuiRegistryError('REGISTRY_UNREADABLE', 'SUI_MEV_REGISTRY_FILE must be a regular file <= 1 MiB');
    text = String(readFile(file, 'utf8'));
  } else if (typeof json === 'string' && json.trim()) {
    if (json.length > MAX_REGISTRY_BYTES) throw new SuiRegistryError('REGISTRY_UNREADABLE', 'inline registry exceeds 1 MiB');
    text = json;
  } else {
    return null;
  }
  let raw;
  try {
    raw = JSON.parse(text);
  } catch {
    throw new SuiRegistryError('INVALID_REGISTRY_JSON', 'route registry is not valid JSON');
  }
  return validateSuiRouteRegistry(raw);
}

// -----------------------------------------------------------------------------------------------------------------
// Exact BigInt state gates
// -----------------------------------------------------------------------------------------------------------------

function readPath(json, path) {
  let cursor = json;
  for (const key of path.split('.')) {
    if (cursor === null || typeof cursor !== 'object' || !Object.hasOwn(cursor, key)) return null;
    cursor = cursor[key];
  }
  if (typeof cursor === 'string' && DECIMAL_RE.test(cursor)) return BigInt(cursor);
  if (typeof cursor === 'number' && Number.isSafeInteger(cursor) && cursor >= 0) return BigInt(cursor);
  return null;
}

function fieldValue(field, objects) {
  if (Object.hasOwn(field, 'value')) return BigInt(field.value);
  const object = objects.get(field.object);
  const value = object ? readPath(object.json, field.path) : null;
  if (value === null) return null;
  return field.square ? value * value : value;
}

/** Evaluate `left op right` as exact rationals (num / den), with an optional relative margin in bps. */
export function evaluateGates(gates, objects) {
  for (let i = 0; i < gates.length; i += 1) {
    const gate = gates[i];
    const ln = fieldValue(gate.left.num, objects);
    const ld = fieldValue(gate.left.den, objects);
    const rn = fieldValue(gate.right.num, objects);
    const rd = fieldValue(gate.right.den, objects);
    if (ln === null || ld === null || rn === null || rd === null) return { ok: false, reason: 'GATE_FIELD_UNREADABLE', gate: i };
    if (ld <= 0n || rd <= 0n) return { ok: false, reason: 'GATE_ZERO_DENOMINATOR', gate: i };
    const margin = BigInt(gate.marginBps);
    const left = ln * rd * BPS;
    const right = rn * ld * (gate.op === 'gt' || gate.op === 'gte' ? BPS + margin : BPS - margin);
    const pass = gate.op === 'gt' ? left > right : gate.op === 'gte' ? left >= right : gate.op === 'lt' ? left < right : left <= right;
    if (!pass) return { ok: false, reason: 'GATE_NOT_MET', gate: i };
  }
  return { ok: true, reason: null, gate: null };
}

// -----------------------------------------------------------------------------------------------------------------
// Producer
// -----------------------------------------------------------------------------------------------------------------

function isDeepBookPoolType(typeRepr, baseType, quoteType) {
  try {
    const ast = parseTypeTag(typeRepr);
    return ast.kind === 'struct' && ast.module === 'pool' && ast.name === 'Pool' && ast.typeParams.length === 2 &&
      sameTypeTag(ast.typeParams[0], baseType) && sameTypeTag(ast.typeParams[1], quoteType);
  } catch {
    return false;
  }
}

function resolveRoute(route, fetched, sharedCache, operator) {
  const inputs = new Map();
  const shared = [];
  const owned = [];
  for (const [objectId, { mutable }] of route.objectRefs) {
    const object = fetched.get(objectId) ?? null;
    const cached = sharedCache.get(objectId);
    if (cached && (!object || object.owner.kind === 'Shared')) {
      inputs.set(objectId, { kind: 'shared', objectId, initialSharedVersion: cached.initialSharedVersion, mutable });
      shared.push([objectId, cached.initialSharedVersion, mutable]);
    } else if (object && (object.owner.kind === 'Immutable' || (object.owner.kind === 'AddressOwner' && operator && object.owner.address === operator))) {
      inputs.set(objectId, { kind: 'owned', objectId, version: object.version, digest: object.digest });
      if (object.owner.kind === 'AddressOwner') owned.push([objectId, object.version]);
    } else {
      return { ok: false, reason: object ? 'OBJECT_OWNER_UNUSABLE' : 'OBJECT_NOT_FOUND' };
    }
  }
  const typeOf = (objectId) => fetched.get(objectId)?.type ?? sharedCache.get(objectId)?.type ?? null;
  for (const [objectId, expected] of route.objectTypes) {
    const actual = typeOf(objectId);
    if (!actual || !sameTypeTag(actual, expected)) return { ok: false, reason: 'OBJECT_TYPE_MISMATCH' };
  }
  if (inputs.get(route.flash.poolId)?.kind !== 'shared') return { ok: false, reason: 'FLASH_POOL_NOT_SHARED' };
  if (!isDeepBookPoolType(typeOf(route.flash.poolId), route.flash.baseType, route.flash.quoteType)) {
    return { ok: false, reason: 'FLASH_POOL_TYPE_MISMATCH' };
  }
  return { ok: true, inputs, shared, owned };
}

function materializeStage(stage, inputs) {
  return {
    inputType: stage.inputType,
    outputType: stage.outputType,
    calls: stage.calls.map((call) => ({
      target: call.target,
      typeArgs: [...call.typeArgs],
      args: call.args.map((arg) => (arg === '$coin' ? '$coin' : Object.hasOwn(arg, 'object') ? { ...inputs.get(arg.object) } : { ...arg })),
    })),
    ...(stage.output ? { output: { ...stage.output } } : {}),
  };
}

/**
 * Registry-driven live candidate producer. `produce({ rpc, checkpoint, checkpointMs })` returns keeper feed entries
 * (`{ kind, routeId, plan, checkpoint, oracleMs, valuation?, sharedObjects, ownedObjects }`), at most `maxCandidates`.
 */
export function createSuiLiveCandidateProducer({ registry, operator = null, maxCandidates = 100 } = {}) {
  if (!registry || !Array.isArray(registry.routes)) throw new SuiRegistryError('INVALID_REGISTRY', 'a validated route registry is required');
  if (!Number.isInteger(maxCandidates) || maxCandidates < 1 || maxCandidates > 100) throw new SuiRegistryError('INVALID_REGISTRY', 'maxCandidates must be 1..100');
  const owner = operator ? normalizeSuiAddress(operator) : null;
  const sharedCache = new Map(); // objectId -> { initialSharedVersion, type } (immutable once shared)
  let last = { ticks: 0, routes: registry.routes.length, objectsFetched: 0, candidates: 0, skipped: [] };

  async function produce({ rpc, checkpoint, checkpointMs } = {}) {
    if (!rpc || typeof rpc.multiGetObjects !== 'function') throw new SuiRegistryError('RPC_OBJECTS_UNSUPPORTED', 'rpc.multiGetObjects is required');
    const routes = registry.routes.filter((route) => route.enabled);
    const need = new Set();
    for (const route of routes) {
      for (const objectId of route.objectRefs.keys()) if (!sharedCache.has(objectId)) need.add(objectId);
      for (const objectId of route.gateObjectIds) need.add(objectId);
      for (const objectId of route.objectTypes.keys()) if (!sharedCache.has(objectId)) need.add(objectId);
    }
    const fetched = new Map();
    const ids = [...need].sort();
    const chunks = [];
    for (let i = 0; i < ids.length; i += MAX_OBJECTS_PER_QUERY) chunks.push(ids.slice(i, i + MAX_OBJECTS_PER_QUERY));
    // The pages are independent reads: fetch them concurrently (one round-trip time for the tick, not one per page).
    const pages = await mapWithConcurrency(chunks, OBJECT_PAGE_CONCURRENCY, (chunk) => rpc.multiGetObjects(chunk));
    for (let c = 0; c < chunks.length; c += 1) {
      const chunk = chunks[c];
      const rows = pages[c];
      if (!Array.isArray(rows) || rows.length !== chunk.length) throw new SuiRegistryError('RPC_OBJECTS_INVALID', 'multiGetObjects returned a mismatched page');
      chunk.forEach((objectId, j) => {
        const row = rows[j] ?? null;
        if (row && row.objectId !== objectId) throw new SuiRegistryError('RPC_OBJECTS_INVALID', 'multiGetObjects returned a different object');
        fetched.set(objectId, row);
        if (row?.owner?.kind === 'Shared' && !sharedCache.has(objectId)) {
          sharedCache.set(objectId, Object.freeze({ initialSharedVersion: row.owner.initialSharedVersion, type: row.type }));
        }
      });
    }
    const entries = [];
    const skipped = [];
    for (const route of routes) {
      const resolved = resolveRoute(route, fetched, sharedCache, owner);
      if (!resolved.ok) {
        skipped.push({ routeId: route.id, reason: resolved.reason });
        continue;
      }
      const gate = evaluateGates(route.gates, fetched);
      if (!gate.ok) {
        skipped.push({ routeId: route.id, reason: gate.reason, gate: gate.gate });
        continue;
      }
      const pool = resolved.inputs.get(route.flash.poolId);
      for (const amount of route.flash.amounts) {
        if (entries.length >= maxCandidates) break;
        const plan = {
          ...(route.kind === 'lst'
            ? {
              protocol: route.plan.protocol,
              dex: route.plan.dex,
              direction: route.plan.direction,
              swap: materializeStage(route.plan.swap, resolved.inputs),
              conversion: materializeStage(route.plan.conversion, resolved.inputs),
            }
            : {
              protocol: route.plan.protocol,
              action: route.plan.action,
              liquidation: materializeStage(route.plan.liquidation, resolved.inputs),
              unwind: route.plan.unwind.map((stage) => materializeStage(stage, resolved.inputs)),
            }),
          flash: {
            packageId: route.flash.packageId,
            pool: { objectId: pool.objectId, initialSharedVersion: pool.initialSharedVersion, mutable: true },
            baseType: route.flash.baseType,
            quoteType: route.flash.quoteType,
            side: route.flash.side,
            amount,
          },
          minProfitUnits: route.minProfitUnits,
        };
        entries.push({
          kind: route.kind,
          routeId: route.id,
          plan,
          checkpoint: String(checkpoint),
          oracleMs: checkpointMs,
          ...(route.valuation ? { valuation: { ...route.valuation } } : {}),
          sharedObjects: resolved.shared.map((row) => [...row]),
          ownedObjects: resolved.owned.map((row) => [...row]),
        });
      }
    }
    last = { ticks: last.ticks + 1, routes: routes.length, objectsFetched: fetched.size, candidates: entries.length, skipped };
    return entries;
  }

  return Object.freeze({
    schema: SUI_CANDIDATE_PRODUCER_SCHEMA,
    packages: registry.packages,
    produce,
    describe: () => Object.freeze({ schema: SUI_CANDIDATE_PRODUCER_SCHEMA, ...last, sharedObjectsCached: sharedCache.size }),
  });
}
