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
import { normalizeFlashloanSource, waterFillSuiFlashloan } from './sui_flashloan_optimizer.mjs';
import {
  SUPPORTED_CLMM_VENUES, cetusTickNodeId, decodeCetusClmmWithinKnownRange, decodeCetusTickNode, decodeCetusTickTable,
  decodeFlashloanLenderSnapshot,
} from './sui_pool_snapshot_decoder.mjs';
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
const FLASH_CALL_RE = /^(borrow|return)_flashloan_(base|quote)$/; // DeepBook V3 pool flash-loan calls (composer-only)
const BPS = 10_000n;
const TICK_NODES_PER_SIDE = 8; // tick skip-list nodes read per CLMM leg and side of the current tick, every tick
const SIZING_MAX_EVALUATIONS = 1_024; // cycle quotes one sized route may spend (the proven worst case is < 510)
const FRAMEWORK_PACKAGE_IDS = Object.freeze(['0x1', '0x2', '0x3'].map(normalizeSuiAddress));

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

// W69 round 2: every registry object has a closed key set (an unknown key is refused, never ignored), so a field the
// loader does not read cannot ride along in a tampered file. Messages name the object, never the key or its value.
function onlyKeys(value, allowed, label) {
  for (const key of Object.keys(value)) if (!allowed.includes(key)) bad(`${label} has an unknown key`);
  return value;
}
const REGISTRY_KEYS = ['schema', 'routes'];
const ROUTE_KEYS = ['id', 'kind', 'enabled', 'protocol', 'dex', 'direction', 'action', 'flash', 'stages', 'minProfitUnits', 'valuation', 'sizing', 'objectTypes', 'gates'];
const FLASH_KEYS = ['venue', 'packageId', 'poolId', 'baseType', 'quoteType', 'side', 'amounts', 'maxBorrow'];
const STAGE_KEYS = ['inputType', 'outputType', 'calls', 'output'];
const CALL_KEYS = ['target', 'typeArgs', 'args'];
const SIZING_KEYS = ['legs', 'flashState', 'lenders'];
const LEG_KEYS = {
  cpmm: ['kind', 'feeBps', 'reserveIn', 'reserveOut'],
  linear: ['kind', 'feeBps', 'rateNum', 'rateDen'],
  clmm: ['kind', 'feeBps', 'object', 'aToB', 'venue'],
};
const LENDER_KEYS = ['source', 'object', 'state', 'borrow', 'repay', 'side', 'baseType', 'quoteType', 'packageId'];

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
  if (FRAMEWORK_PACKAGE_IDS.includes(pkg)) {
    if (!FRAMEWORK_CALL_ALLOWLIST.has(target)) bad(`${label} calls a framework function the live signer refuses`);
  } else {
    packages.add(pkg);
  }
  return target;
}

function pureArg(raw, label) {
  onlyKeys(raw, ['pure', 'value'], label);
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
  const stage = onlyKeys(plainObject(raw, label), STAGE_KEYS, label);
  const inputType = moveType(stage.inputType, `${label}.inputType`);
  const outputType = moveType(stage.outputType, `${label}.outputType`);
  if (!Array.isArray(stage.calls) || stage.calls.length === 0 || stage.calls.length > MAX_CALLS) bad(`${label}.calls must hold 1..${MAX_CALLS} calls`);
  let usesCoin = false;
  const calls = stage.calls.map((rawCall, callIndex) => {
    const call = onlyKeys(plainObject(rawCall, `${label}.calls[${callIndex}]`), CALL_KEYS, `${label}.calls[${callIndex}]`);
    const target = moveTarget(call.target, `${label}.calls[${callIndex}].target`, ctx.packages);
    ctx.stageTargets.add(target);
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
        onlyKeys(spec, ['call', 'index'], where);
        if (!Number.isInteger(spec.call) || spec.call < 0 || spec.call >= callIndex) bad(`${where}.call must reference an earlier call`);
        if (spec.index !== undefined && (!Number.isInteger(spec.index) || spec.index < 0 || spec.index > 65_535)) bad(`${where}.index is invalid`);
        return spec.index === undefined ? { call: spec.call } : { call: spec.call, index: spec.index };
      }
      if (Object.hasOwn(spec, 'object')) {
        onlyKeys(spec, ['object', 'mutable'], where);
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
    const out = onlyKeys(plainObject(stage.output, `${label}.output`), ['call', 'index'], `${label}.output`);
    if (!Number.isInteger(out.call) || out.call < 0 || out.call >= calls.length) bad(`${label}.output.call is invalid`);
    if (out.index !== undefined && (!Number.isInteger(out.index) || out.index < 0 || out.index > 65_535)) bad(`${label}.output.index is invalid`);
    output = out.index === undefined ? { call: out.call } : { call: out.call, index: out.index };
  }
  return { inputType, outputType, calls, ...(output ? { output } : {}) };
}

function normalizeField(raw, label, ctx) {
  const field = plainObject(raw, label);
  onlyKeys(field, Object.hasOwn(field, 'value') ? ['value'] : ['object', 'path', 'square'], label);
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
    onlyKeys(operand, ['num', 'den'], label);
    return {
      num: normalizeField(operand.num, `${label}.num`, ctx),
      den: operand.den === undefined ? { value: '1' } : normalizeField(operand.den, `${label}.den`, ctx),
    };
  }
  return { num: normalizeField(operand, label, ctx), den: { value: '1' } };
}

// -----------------------------------------------------------------------------------------------------------------
// W68 sizing model: the route's exact quote legs + its lender ladder, read from live object state every tick
// -----------------------------------------------------------------------------------------------------------------

const SIZING_LEG_KINDS = 'cpmm, linear or clmm';

// A lender's borrow / repay call: an exact target that is NEVER added to the stage package allowlist (the live signer
// allowlists it by exact target, only as a composer borrow -> repay pair). Framework packages cannot lend.
function lenderTarget(value, label) {
  if (typeof value !== 'string') bad(`${label} must be pkg::module::function`);
  const parts = value.trim().split('::');
  if (parts.length !== 3 || !IDENT_RE.test(parts[1]) || !IDENT_RE.test(parts[2])) bad(`${label} must be pkg::module::function`);
  const pkg = address(parts[0], `${label} package`);
  if (FRAMEWORK_PACKAGE_IDS.includes(pkg)) bad(`${label} may not call a framework package`);
  return `${pkg}::${parts[1]}::${parts[2]}`;
}

function normalizeLenderCall(raw, label, tokens, objects) {
  const step = onlyKeys(plainObject(raw, label), CALL_KEYS, label);
  const target = lenderTarget(step.target, `${label}.target`);
  const typeArgs = step.typeArgs ?? [];
  if (!Array.isArray(typeArgs) || typeArgs.length > MAX_TYPE_ARGS) bad(`${label}.typeArgs is invalid`);
  if (!Array.isArray(step.args) || step.args.length > MAX_ARGS) bad(`${label}.args is invalid`);
  const seen = new Set();
  const args = step.args.map((arg, i) => {
    const where = `${label}.args[${i}]`;
    if (typeof arg === 'string') {
      if (!tokens.includes(arg) || seen.has(arg)) bad(`${where} is not one of ${tokens.join(', ')} (each once)`);
      seen.add(arg);
      return arg;
    }
    const spec = plainObject(arg, where);
    if (Object.hasOwn(spec, 'object')) {
      onlyKeys(spec, ['object', 'mutable'], where);
      const objectId = address(spec.object, `${where}.object`);
      if (spec.mutable !== undefined && typeof spec.mutable !== 'boolean') bad(`${where}.mutable must be a boolean`);
      objects.set(objectId, { mutable: (objects.get(objectId)?.mutable ?? false) || spec.mutable !== false, where });
      return { object: objectId };
    }
    if (Object.hasOwn(spec, 'pure')) return pureArg(spec, where);
    return bad(`${where} must be a token, { object } or { pure }`);
  });
  if (seen.size !== tokens.length) bad(`${label}.args must use ${tokens.join(', ')} exactly once`);
  return { target, typeArgs: typeArgs.map((t, i) => moveType(t, `${label}.typeArgs[${i}]`)), args };
}

function addLenderCall(ctx, target, role, label) {
  if (ctx.lenderCalls.has(target) && ctx.lenderCalls.get(target) !== role) bad(`${label} is both a borrow and a repay call`);
  ctx.lenderCalls.set(target, role);
}

// One declared lender's [borrow, repay] pair: the live signer only lets a borrow's receipt reach a repay it was paired with.
function addLenderPair(ctx, borrowTarget, repayTarget, label) {
  addLenderCall(ctx, borrowTarget, 'borrow', `${label} borrow`);
  addLenderCall(ctx, repayTarget, 'repay', `${label} repay`);
  ctx.lenderPairs.set(`${borrowTarget}|${repayTarget}`, Object.freeze([borrowTarget, repayTarget]));
}

/**
 * `sizing`: { legs: 2..4 exact quote legs ({ kind: "cpmm", reserveIn, reserveOut, feeBps? } | { kind: "linear",
 * rateNum, rateDen, feeBps? } with gate-style { object, path } / { value } fields, or { kind: "clmm", object, aToB,
 * venue? } decoded from the pool object), flashState? (object holding the flash pool's vault, default the pool),
 * lenders?: up to 7 more lenders { source, object, state?, ... } }. A DeepBook V3 lender declares packageId?,
 * baseType, quoteType and side; any other source declares its allowlisted borrow { target, typeArgs, args with
 * $lender, $amount } -> (Coin<T>, Receipt) and repay { ..., args with $lender, $repayCoin, $receipt } calls. A lender
 * without those calls, or a Cetus flash swap (no Coin + receipt pair), is kept only to be refused with a reason.
 *
 * Isolation (W68 round 2): lender calls go to `ctx.lenderCalls` (exact targets), never to the stage package allowlist;
 * lender objects go to the lender's own `refs` (resolved and locked only when a sized PTB actually borrows from it),
 * never to the route's `objectRefs`; sizing state goes to `ctx.sizingObjectIds` (read only while sizing is on). A
 * lender object may not be a stage object, the flash pool, another lender, or an extra argument of a lender call.
 */
function normalizeSizing(raw, label, ctx, flash, assetType) {
  const sizing = onlyKeys(plainObject(raw, `${label}.sizing`), SIZING_KEYS, `${label}.sizing`);
  const sizingCtx = { gateObjectIds: ctx.sizingObjectIds };
  if (!Array.isArray(sizing.legs) || sizing.legs.length < 2 || sizing.legs.length > 4) bad(`${label}.sizing.legs must hold 2..4 legs`);
  const legs = sizing.legs.map((rawLeg, i) => {
    const where = `${label}.sizing.legs[${i}]`;
    const leg = plainObject(rawLeg, where);
    onlyKeys(leg, Object.hasOwn(LEG_KEYS, leg.kind) ? LEG_KEYS[leg.kind] : ['kind'], where);
    const feeBps = leg.feeBps === undefined ? '0' : decimal(leg.feeBps, `${where}.feeBps`, 0n, 9_999n);
    if (leg.kind === 'cpmm' || leg.kind === 'linear') {
      const [a, b] = leg.kind === 'cpmm' ? ['reserveIn', 'reserveOut'] : ['rateNum', 'rateDen'];
      return { kind: leg.kind, feeBps, [a]: normalizeField(leg[a], `${where}.${a}`, sizingCtx), [b]: normalizeField(leg[b], `${where}.${b}`, sizingCtx) };
    }
    if (leg.kind !== 'clmm') bad(`${where}.kind must be ${SIZING_LEG_KINDS}`);
    if (typeof leg.aToB !== 'boolean') bad(`${where}.aToB must be a boolean`);
    if (leg.venue !== undefined && !SUPPORTED_CLMM_VENUES.includes(leg.venue)) bad(`${where}.venue is not a decoded CLMM venue`);
    const object = address(leg.object, `${where}.object`);
    ctx.sizingObjectIds.add(object);
    return { kind: 'clmm', object, aToB: leg.aToB, venue: leg.venue ?? null };
  });
  const flashState = sizing.flashState === undefined ? flash.poolId : address(sizing.flashState, `${label}.sizing.flashState`);
  ctx.sizingObjectIds.add(flashState);
  const lendersRaw = sizing.lenders ?? [];
  if (!Array.isArray(lendersRaw) || lendersRaw.length > MAX_AMOUNTS - 1) bad(`${label}.sizing.lenders must hold at most ${MAX_AMOUNTS - 1} lenders`);
  const mains = new Set([flash.poolId]);
  const lenders = lendersRaw.map((rawLender, i) => {
    const where = `${label}.sizing.lenders[${i}]`;
    const lender = onlyKeys(plainObject(rawLender, where), LENDER_KEYS, where);
    let source;
    try {
      source = normalizeFlashloanSource(lender.source);
    } catch {
      bad(`${where}.source is not a lender the decoders read`);
    }
    const object = address(lender.object, `${where}.object`);
    const state = lender.state === undefined ? object : address(lender.state, `${where}.state`);
    const encodable = source === 'DEEPBOOK_V3' || (source !== 'CETUS_FLASH_SWAP' && lender.borrow !== undefined && lender.repay !== undefined);
    if (!encodable) return { source, object, state, encoding: null, refs: new Map() };
    if (ctx.objectRefs.has(object) || mains.has(object)) bad(`${where}.object is already used by this route`);
    mains.add(object);
    ctx.sizingObjectIds.add(state);
    const refs = new Map([[object, { mutable: true, where: `${where}.object` }]]);
    if (source !== 'DEEPBOOK_V3') {
      const borrow = normalizeLenderCall(lender.borrow, `${where}.borrow`, ['$lender', '$amount'], refs);
      const repay = normalizeLenderCall(lender.repay, `${where}.repay`, ['$lender', '$repayCoin', '$receipt'], refs);
      if (borrow.target === repay.target) bad(`${where}.borrow and repay must be different calls`);
      addLenderPair(ctx, borrow.target, repay.target, `${where}`);
      return { source, object, state, encoding: 'call', borrow, repay, refs };
    }
    if (lender.side !== 'base' && lender.side !== 'quote') bad(`${where}.side must be base or quote`);
    const baseType = moveType(lender.baseType, `${where}.baseType`);
    const quoteType = moveType(lender.quoteType, `${where}.quoteType`);
    if (sameTypeTag(baseType, quoteType) || !sameTypeTag(lender.side === 'base' ? baseType : quoteType, assetType)) {
      bad(`${where} must lend the route's profit asset`);
    }
    const packageId = lender.packageId === undefined ? flash.packageId : address(lender.packageId, `${where}.packageId`);
    if (FRAMEWORK_PACKAGE_IDS.includes(packageId)) bad(`${where}.packageId may not be a framework package`);
    if (packageId !== flash.packageId) {
      // A DeepBook package that only this lender introduces is allowlisted by its two flash-loan targets alone.
      addLenderPair(ctx, `${packageId}::pool::borrow_flashloan_${lender.side}`, `${packageId}::pool::return_flashloan_${lender.side}`, `${where}.packageId`);
    }
    return { source, object, state, encoding: 'deepbook_v3', side: lender.side, baseType, quoteType, packageId, refs };
  });
  // Extra lender-call objects: never a lender / pool object. Each lender keeps its OWN declared mutability (W68 round
  // 3): a stage object (e.g. the 0x6 Clock, read-only) is never upgraded here; only a PTB that actually borrows from a
  // lender asking for it mutably takes it mutably (the builder merges the input, the producer the lock).
  for (const lender of lenders) {
    for (const [objectId, ref] of lender.refs) {
      if (objectId !== lender.object && mains.has(objectId)) bad(`${ref.where} is a flash-loan lender object`);
    }
  }
  const frozen = lenders.map((lender) => Object.freeze({
    ...lender,
    refs: new Map([...lender.refs].map(([objectId, ref]) => [objectId, { mutable: ref.mutable }])),
  }));
  return Object.freeze({ legs, flashState, lenders: Object.freeze(frozen) });
}

function normalizeRoute(raw, index, seen) {
  const label = `routes[${index}]`;
  const route = onlyKeys(plainObject(raw, label), ROUTE_KEYS, label);
  if (typeof route.id !== 'string' || !ROUTE_ID_RE.test(route.id)) bad(`${label}.id is invalid`);
  if (seen.has(route.id)) bad(`${label}.id is duplicated`);
  seen.add(route.id);
  const kind = route.kind;
  if (kind !== 'lst' && kind !== 'lending') bad(`${label}.kind must be "lst" or "lending"`);
  if (route.enabled !== undefined && typeof route.enabled !== 'boolean') bad(`${label}.enabled must be a boolean`);
  const ctx = {
    packages: new Set(), objectRefs: new Map(), gateObjectIds: new Set(),
    // W68 sizing: stage call targets, registry lender calls (exact target -> borrow | repay) and sizing-only reads.
    stageTargets: new Set(), lenderCalls: new Map(), lenderPairs: new Map(), sizingObjectIds: new Set(),
  };

  const flashRaw = onlyKeys(plainObject(route.flash, `${label}.flash`), FLASH_KEYS, `${label}.flash`);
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
    // Owner cap on the total borrow of a sized route (all lenders together); never raised by the sizer.
    maxBorrow: flashRaw.maxBorrow === undefined ? null : decimal(flashRaw.maxBorrow, `${label}.flash.maxBorrow`, 1n),
  };
  if (sameTypeTag(flash.baseType, flash.quoteType)) bad(`${label}.flash base and quote types must differ`);
  ctx.packages.add(flash.packageId);
  ctx.objectRefs.set(flash.poolId, { mutable: true });

  let protocol;
  let plan;
  const stagesRaw = onlyKeys(plainObject(route.stages, `${label}.stages`), kind === 'lst' ? ['swap', 'conversion'] : ['liquidation', 'unwind'], `${label}.stages`);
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
    const v = onlyKeys(plainObject(route.valuation, `${label}.valuation`), ['numerator', 'denominator'], `${label}.valuation`);
    valuation = { numerator: decimal(v.numerator, `${label}.valuation.numerator`, 1n), denominator: decimal(v.denominator, `${label}.valuation.denominator`, 1n) };
  }
  if (!sameTypeTag(profitType, SUI_TYPE) && !valuation) bad(`${label}.valuation is required when the profit asset is not SUI`);

  const sizing = route.sizing === undefined ? null : normalizeSizing(route.sizing, label, ctx, flash, profitType);

  const objectTypes = new Map();
  if (route.objectTypes !== undefined) {
    for (const [id, type] of Object.entries(plainObject(route.objectTypes, `${label}.objectTypes`))) {
      objectTypes.set(address(id, `${label}.objectTypes key`), moveType(type, `${label}.objectTypes value`));
    }
  }
  const gatesRaw = route.gates ?? [];
  if (!Array.isArray(gatesRaw) || gatesRaw.length > MAX_GATES) bad(`${label}.gates must hold at most ${MAX_GATES} gates`);
  const gates = gatesRaw.map((rawGate, i) => {
    const gate = onlyKeys(plainObject(rawGate, `${label}.gates[${i}]`), ['left', 'op', 'right', 'marginBps'], `${label}.gates[${i}]`);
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
    sizing,
    objectTypes,
    gates: Object.freeze(gates),
    objectRefs: ctx.objectRefs,
    gateObjectIds: ctx.gateObjectIds,
    sizingObjectIds: ctx.sizingObjectIds,
    packages: ctx.packages,
    stageTargets: ctx.stageTargets,
    lenderCalls: ctx.lenderCalls,
    lenderPairs: ctx.lenderPairs,
  });
}

/** Strictly validate a parsed route registry. Throws `SuiRegistryError` (field labels only, never values). */
export function validateSuiRouteRegistry(raw) {
  const registry = onlyKeys(plainObject(raw, 'registry'), REGISTRY_KEYS, 'registry');
  if (registry.schema !== SUI_ROUTE_REGISTRY_SCHEMA) bad(`registry.schema must be ${SUI_ROUTE_REGISTRY_SCHEMA}`);
  if (!Array.isArray(registry.routes) || registry.routes.length > MAX_ROUTES) bad(`registry.routes must hold at most ${MAX_ROUTES} routes`);
  const seen = new Set();
  const routes = registry.routes.map((route, i) => normalizeRoute(route, i, seen));
  // W69 round 2: the Move packages and lender pairs the live signer may admit come from ENABLED routes only; a disabled
  // (watch-only, never produced) route contributes nothing to the allowlist. Every route is still validated, and the
  // lender-call isolation below still spans all routes.
  const packages = new Set();
  for (const route of routes) if (route.enabled) for (const pkg of route.packages) packages.add(pkg);
  // Lender calls are registry-wide: no stage of ANY route may call one (a sibling's borrow / repay included), and one
  // target is never both a borrow and a repay. The live signer allowlists them by exact target, only as pairs.
  const lenderCalls = new Map();
  const lenderPairs = new Map();
  // Every DeepBook package a route borrows from (its flash pool's, or a DeepBook lender's): its pool flash-loan calls
  // belong to the composer only, never to a stage.
  const flashPackages = new Set();
  routes.forEach((route, i) => {
    flashPackages.add(route.flash.packageId);
    for (const lender of route.sizing?.lenders ?? []) if (lender.encoding === 'deepbook_v3') flashPackages.add(lender.packageId);
    for (const [target, role] of route.lenderCalls) {
      if (lenderCalls.has(target) && lenderCalls.get(target) !== role) bad(`routes[${i}].sizing.lenders: a call is both a borrow and a repay`);
      lenderCalls.set(target, role);
    }
    if (route.enabled) for (const [key, pair] of route.lenderPairs) lenderPairs.set(key, pair);
  });
  routes.forEach((route, i) => {
    for (const target of route.stageTargets) {
      if (lenderCalls.has(target)) bad(`routes[${i}].stages call a registry flash-loan lender call`);
      const [pkg, mod, fn] = target.split('::');
      if (flashPackages.has(pkg) && mod === 'pool' && FLASH_CALL_RE.test(fn)) bad(`routes[${i}].stages call a DeepBook flash-loan call`);
    }
  });
  return Object.freeze({
    schema: SUI_ROUTE_REGISTRY_SCHEMA, routes: Object.freeze(routes), packages, lenderCalls,
    lenderPairs: Object.freeze([...lenderPairs.values()]),
  });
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

function resolveObject(objectId, mutable, fetched, sharedCache, operator) {
  const object = fetched.get(objectId) ?? null;
  const cached = sharedCache.get(objectId);
  if (cached && (!object || object.owner.kind === 'Shared')) {
    return { ok: true, input: { kind: 'shared', objectId, initialSharedVersion: cached.initialSharedVersion, mutable }, shared: [objectId, cached.initialSharedVersion, mutable], owned: null };
  }
  if (object && (object.owner.kind === 'Immutable' || (object.owner.kind === 'AddressOwner' && operator && object.owner.address === operator))) {
    return { ok: true, input: { kind: 'owned', objectId, version: object.version, digest: object.digest }, shared: null, owned: object.owner.kind === 'AddressOwner' ? [objectId, object.version] : null };
  }
  return { ok: false, reason: object ? 'OBJECT_OWNER_UNUSABLE' : 'OBJECT_NOT_FOUND' };
}

function resolveRoute(route, fetched, sharedCache, operator) {
  const inputs = new Map();
  const shared = [];
  const owned = [];
  for (const [objectId, { mutable }] of route.objectRefs) {
    const resolved = resolveObject(objectId, mutable, fetched, sharedCache, operator);
    if (!resolved.ok) return { ok: false, reason: resolved.reason };
    inputs.set(objectId, resolved.input);
    if (resolved.shared) shared.push(resolved.shared);
    if (resolved.owned) owned.push(resolved.owned);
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

// A dynamic-field object (`Field { name, value }`, e.g. a DeepBook PoolInner) is read through its value. JSON-RPC
// wraps that struct value as `{ type, fields }`; GraphQL returns the fields directly.
const stateRow = (row) => {
  if (!row?.json || typeof row.json.value !== 'object' || row.json.value === null || !Object.hasOwn(row.json, 'name')) return row;
  const value = row.json.value;
  const inner = value.fields && typeof value.fields === 'object' && !Array.isArray(value.fields) ? value.fields : value;
  return { ...row, json: inner };
};

/** Resolves one sized lender's objects (main + extra call arguments); an unusable object refuses that lender only. */
function resolveLender(lender, routeInputs, fetched, sharedCache, operator) {
  const inputs = new Map();
  const shared = [];
  const owned = [];
  for (const [objectId, { mutable }] of lender.refs) {
    const known = routeInputs.get(objectId);
    if (known) { // also a stage object, already locked: a lender that needs it mutably upgrades this PTB's lock only
      if (known.kind === 'shared' && mutable && !known.mutable) {
        inputs.set(objectId, { ...known, mutable: true });
        shared.push([objectId, known.initialSharedVersion, true]);
      } else {
        inputs.set(objectId, known);
      }
      continue;
    }
    const resolved = resolveObject(objectId, mutable, fetched, sharedCache, operator);
    if (!resolved.ok) return { ok: false, reason: `LENDER_${resolved.reason}` };
    inputs.set(objectId, resolved.input);
    if (resolved.shared) shared.push(resolved.shared);
    if (resolved.owned) owned.push(resolved.owned);
  }
  if (inputs.get(lender.object).kind !== 'shared') return { ok: false, reason: 'LENDER_NOT_SHARED' };
  if (lender.encoding === 'deepbook_v3') {
    const type = fetched.get(lender.object)?.type ?? sharedCache.get(lender.object)?.type ?? null;
    if (!isDeepBookPoolType(type, lender.baseType, lender.quoteType)) return { ok: false, reason: 'LENDER_POOL_TYPE_MISMATCH' };
  }
  return { ok: true, inputs, shared, owned };
}

/** One row per shared object, mutable if any row (stage or used lender) takes it mutably. */
function mergeSharedRows(rows) {
  const byId = new Map();
  for (const [objectId, version, mutable] of rows) {
    const prev = byId.get(objectId);
    byId.set(objectId, prev ? [objectId, prev[1], prev[2] || mutable] : [objectId, version, mutable]);
  }
  return [...byId.values()];
}

/**
 * W69: the tick nodes of one CLMM pool read in THIS page (same `multiGetObjects` call as the pool), and the plan for
 * the next tick. Every node must belong to this pool's `tick_manager.ticks.id`, and nodes extend the range only when
 * they share ONE proven snapshot with the pool: `snapshotOf` maps each object id to the snapshot of the page it came
 * from (`<page>@<checkpoint>`), set only when the transport proved that every row of that page was read at one
 * checkpoint (GraphQL). JSON-RPC `sui_multiGetObjects` reads each object separately and proves nothing (null), so its
 * pool reads no tick nodes and keeps the bounded `[lower, upper)` interval. A node in another page also returns `[]`.
 * A pool without a Cetus tick table has no plan.
 */
export function readCetusPoolTickNodes(poolId, fetched, plans, snapshotOf = null) {
  let table;
  try {
    table = decodeCetusTickTable(fetched.get(poolId), poolId);
  } catch {
    plans.delete(poolId);
    return [];
  }
  const snapshot = snapshotOf?.get(poolId) ?? null;
  if (snapshot === null) { // W69 R3: no shared-snapshot proof for this page: no extension, and no node reads planned
    plans.delete(poolId);
    return [];
  }
  const planned = plans.get(poolId) ?? [];
  const nodes = [];
  if (planned.every((id) => snapshotOf.get(id) === snapshot)) {
    for (const id of planned) {
      const row = fetched.get(id);
      if (!row) continue;
      try {
        const node = decodeCetusTickNode(row);
        if (node.objectId === cetusTickNodeId(table.parent, node.score) &&
            (!node.parentOwner || node.parentOwner === table.parent)) {
          nodes.push(node);
        }
      } catch { /* a missing or unreadable node proves nothing */ }
    }
  }
  const known = [...new Set([...table.heads, ...nodes.flatMap((node) => [node.score, node.prev ?? node.score, ...node.nexts])])]
    .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  const at = known.findLastIndex((value) => value <= table.score) + 1;
  plans.set(poolId, known.slice(Math.max(0, at - TICK_NODES_PER_SIDE), at + TICK_NODES_PER_SIDE).map((value) => cetusTickNodeId(table.parent, value)));
  return nodes;
}

// W69: the gas a sized route is charged, in its settle (profit) token: the keeper's gas budget (the most the PTB can
// be charged, in MIST), priced with the route's own valuation (MIST per unit) when it does not settle in SUI. Null
// (-> NO_GAS_PRICE) without the keeper's reference gas price read, a budget, or that valuation: never an assumed one.
function sizingGasUnits(route, gas) {
  try {
    const mist = BigInt(gas.gasBudgetMist);
    if (BigInt(gas.referenceGasPrice) < 1n || mist < 1n) return null;
    if (sameTypeTag(route.flash.side === 'base' ? route.flash.baseType : route.flash.quoteType, SUI_TYPE)) return mist;
    const [num, den] = [BigInt(route.valuation.numerator), BigInt(route.valuation.denominator)];
    return num < 1n || den < 1n ? null : (mist * den + num - 1n) / num;
  } catch {
    return null;
  }
}

/**
 * Sizes one registry route against this tick's object state: exact quote legs, the lender ladder decoded from chain
 * (the flash pool first, then `sizing.lenders`), water-filled by `waterFillSuiFlashloan` with the owner's listed
 * amounts as grid hints, `flash.maxBorrow` as the cap and the route floor as u64 headroom. Returns the loans for ONE
 * PTB plus the shared / owned objects of the lenders it actually borrows from, or a refusal reason.
 *
 * W69: a CLMM leg quotes only inside its known tick range; the floor is profit NET of gas; a search that stops before
 * its optimality tolerance is refused (`SIZING_NOT_CONVERGED`).
 */
function sizeRoute(route, fetched, routeInputs, pool, sharedCache, operator, gas, tickNodes) {
  const { sizing, flash } = route;
  const rejected = [];
  const gasUnits = sizingGasUnits(route, gas);
  if (gasUnits === null) return { ok: false, reason: 'NO_GAS_PRICE', rejected };
  const legs = [];
  try {
    for (const leg of sizing.legs) {
      if (leg.kind === 'clmm') {
        legs.push(decodeCetusClmmWithinKnownRange(fetched.get(leg.object), { venue: leg.venue, aToB: leg.aToB, expectedObjectId: leg.object, tickNodes: tickNodes.get(leg.object) ?? [] }));
        continue;
      }
      const [a, b] = leg.kind === 'cpmm' ? ['reserveIn', 'reserveOut'] : ['rateNum', 'rateDen'];
      const va = fieldValue(leg[a], fetched);
      const vb = fieldValue(leg[b], fetched);
      if (!va || !vb) return { ok: false, reason: 'SIZING_STATE_UNREADABLE', rejected };
      legs.push({ kind: leg.kind, [a]: va, [b]: vb, feeBps: leg.feeBps });
    }
  } catch {
    return { ok: false, reason: 'SIZING_STATE_UNREADABLE', rejected };
  }
  const ladder = [{ source: 'DEEPBOOK_V3', state: sizing.flashState, encoding: 'deepbook_v3', primary: true, side: flash.side }, ...sizing.lenders];
  const meta = new Map();
  const decoded = [];
  ladder.forEach((lender, i) => {
    const id = `lender:${i}`;
    const refuse = (reason) => rejected.push({ lender: i, source: lender.source, reason });
    if (!lender.encoding) {
      refuse('LENDER_CALL_NOT_ENCODED');
      return;
    }
    let resolved = null;
    if (!lender.primary) {
      resolved = resolveLender(lender, routeInputs, fetched, sharedCache, operator);
      if (!resolved.ok) {
        refuse(resolved.reason);
        return;
      }
    }
    try {
      const snapshot = decodeFlashloanLenderSnapshot(stateRow(fetched.get(lender.state)), { source: lender.source, side: lender.side ?? 'base', id });
      if (lender.encoding === 'deepbook_v3' && snapshot.feePpm !== 0n) throw Object.assign(new Error(), { code: 'DEEPBOOK_FEE_NOT_ENCODED' });
      decoded.push(snapshot);
      meta.set(id, { lender, resolved });
    } catch (err) {
      refuse(typeof err?.code === 'string' ? err.code : 'LENDER_STATE_UNREADABLE');
    }
  });
  if (decoded.length === 0) return { ok: false, reason: 'SIZING_NO_USABLE_LENDER', rejected };
  let result;
  try {
    result = waterFillSuiFlashloan({
      lenders: decoded, legs, maxBorrow: flash.maxBorrow, borrowHints: flash.amounts, minProfitUnits: route.minProfitUnits,
      gasCostMist: gasUnits, maxEvaluations: SIZING_MAX_EVALUATIONS, // no valuation: profit and gas are both settle-token units
    });
  } catch {
    return { ok: false, reason: 'SIZING_FAILED', rejected };
  }
  for (const r of result.rejectedLenders) rejected.push({ lender: Number(r.lenderId.slice(7)), source: r.source, reason: r.reason });
  if (!result.ok) return { ok: false, reason: `SIZING_${result.reason}`, rejected };
  const best = result.best;
  if (best.netProfitMist < BigInt(route.minProfitUnits)) return { ok: false, reason: 'SIZED_PROFIT_BELOW_FLOOR', rejected };
  const shared = [];
  const owned = [];
  const loans = best.loans.map((loan) => {
    const { lender, resolved } = meta.get(loan.lenderId);
    const amount = loan.borrowAmount.toString();
    if (lender.primary) {
      return { kind: 'deepbook_v3', packageId: flash.packageId, pool: { objectId: pool.objectId, initialSharedVersion: pool.initialSharedVersion, mutable: true }, baseType: flash.baseType, quoteType: flash.quoteType, side: flash.side, amount };
    }
    shared.push(...resolved.shared);
    owned.push(...resolved.owned);
    const input = resolved.inputs.get(lender.object);
    if (lender.encoding === 'deepbook_v3') {
      return { kind: 'deepbook_v3', packageId: lender.packageId, pool: { objectId: input.objectId, initialSharedVersion: input.initialSharedVersion, mutable: true }, baseType: lender.baseType, quoteType: lender.quoteType, side: lender.side, amount };
    }
    const call = (step) => ({ target: step.target, typeArgs: [...step.typeArgs], args: step.args.map((arg) => (typeof arg === 'string' ? arg : Object.hasOwn(arg, 'object') ? { ...resolved.inputs.get(arg.object) } : { ...arg })) });
    return { kind: 'call', coinType: flash.side === 'base' ? flash.baseType : flash.quoteType, lender: { ...input }, amount, fee: loan.flashFee.toString(), borrow: call(lender.borrow), repay: call(lender.repay) };
  });
  const dedupe = (rows) => [...new Map(rows.map((row) => [row[0], row])).values()];
  return {
    ok: true,
    rejected,
    amount: best.borrowAmount.toString(),
    // One primary DeepBook loan compiles to exactly the legacy single-loan PTB.
    loans: loans.length === 1 && meta.get(best.loans[0].lenderId).lender.primary ? null : loans,
    shared: mergeSharedRows(shared),
    owned: dedupe(owned),
    sizing: {
      borrowAmount: best.borrowAmount.toString(),
      expectedProfitUnits: best.grossProfitUnits.toString(),
      gasCostUnits: best.gasCostMist.toString(),
      netProfitUnits: best.netProfitMist.toString(),
      flashFeeUnits: best.flashFee.toString(),
      evaluations: result.evaluations,
      lenders: best.loans.map((loan) => ({ source: loan.source, amount: loan.borrowAmount.toString(), fee: loan.flashFee.toString() })),
    },
  };
}

/**
 * Registry-driven live candidate producer. `produce({ rpc, checkpoint, checkpointMs, gas })` returns keeper feed entries
 * (`{ kind, routeId, plan, checkpoint, oracleMs, valuation?, sharedObjects, ownedObjects }`), at most `maxCandidates`.
 * `gas` = `{ referenceGasPrice, gasBudgetMist }` from the keeper; a sized route without it is refused (`NO_GAS_PRICE`).
 */
export function createSuiLiveCandidateProducer({ registry, operator = null, maxCandidates = 100, sizing = true } = {}) {
  if (!registry || !Array.isArray(registry.routes)) throw new SuiRegistryError('INVALID_REGISTRY', 'a validated route registry is required');
  if (!Number.isInteger(maxCandidates) || maxCandidates < 1 || maxCandidates > 100) throw new SuiRegistryError('INVALID_REGISTRY', 'maxCandidates must be 1..100');
  const owner = operator ? normalizeSuiAddress(operator) : null;
  const sharedCache = new Map(); // objectId -> { initialSharedVersion, type } (immutable once shared)
  const tickPlans = new Map(); // CLMM pool id -> tick-node object ids to read in the next batch
  let last = { ticks: 0, routes: registry.routes.length, objectsFetched: 0, candidates: 0, sized: 0, skipped: [], lenderRejections: [] };

  async function produce({ rpc, checkpoint, checkpointMs, gas = null } = {}) {
    if (!rpc || typeof rpc.multiGetObjects !== 'function') throw new SuiRegistryError('RPC_OBJECTS_UNSUPPORTED', 'rpc.multiGetObjects is required');
    const routes = registry.routes.filter((route) => route.enabled);
    const need = new Set();
    const clmmPools = new Set();
    for (const route of routes) {
      for (const objectId of route.objectRefs.keys()) if (!sharedCache.has(objectId)) need.add(objectId);
      for (const objectId of route.gateObjectIds) need.add(objectId);
      for (const objectId of route.objectTypes.keys()) if (!sharedCache.has(objectId)) need.add(objectId);
      if (sizing && route.sizing) { // sizing reads + lender objects: only while sizing is on
        for (const objectId of route.sizingObjectIds) need.add(objectId);
        for (const lender of route.sizing.lenders) for (const objectId of lender.refs.keys()) if (!sharedCache.has(objectId)) need.add(objectId);
        for (const leg of route.sizing.legs) if (leg.kind === 'clmm') clmmPools.add(leg.object);
      }
    }
    // W69 round 2: pack each CLMM pool with its planned tick nodes (1 + <=16 <= 50) into ONE multiGetObjects chunk so a
    // pool and its skip-list proof are never torn across pages.
    const chunks = [];
    const claimed = new Set();
    for (const poolId of [...clmmPools].sort()) {
      const planned = [...new Set(tickPlans.get(poolId) ?? [])].filter((id) => id !== poolId && !clmmPools.has(id)).sort();
      const group = 1 + planned.length <= MAX_OBJECTS_PER_QUERY
        ? [poolId, ...planned.filter((id) => !claimed.has(id))]
        : [poolId];
      for (const id of group) claimed.add(id);
      const dst = chunks.find((chunk) => chunk.length + group.length <= MAX_OBJECTS_PER_QUERY);
      if (dst) dst.push(...group);
      else chunks.push(group);
    }
    for (const id of [...need].filter((objectId) => !claimed.has(objectId)).sort()) {
      const dst = chunks.find((chunk) => chunk.length < MAX_OBJECTS_PER_QUERY);
      if (dst) dst.push(id);
      else chunks.push([id]);
    }
    const fetched = new Map();
    const snapshotOf = new Map(); // objectId -> `<page>@<checkpoint>` when the transport proved the page's snapshot
    // The pages are independent reads: fetch them concurrently (one round-trip time for the tick, not one per page).
    const pages = await mapWithConcurrency(chunks, OBJECT_PAGE_CONCURRENCY, (chunk) => rpc.multiGetObjects(chunk));
    for (let c = 0; c < chunks.length; c += 1) {
      const chunk = chunks[c];
      const rows = pages[c];
      if (!Array.isArray(rows) || rows.length !== chunk.length) throw new SuiRegistryError('RPC_OBJECTS_INVALID', 'multiGetObjects returned a mismatched page');
      const checkpointRead = typeof rows.snapshotCheckpoint === 'string' && DECIMAL_RE.test(rows.snapshotCheckpoint)
        ? `${c}@${rows.snapshotCheckpoint}`
        : null;
      chunk.forEach((objectId, j) => {
        const row = rows[j] ?? null;
        if (row && row.objectId !== objectId) throw new SuiRegistryError('RPC_OBJECTS_INVALID', 'multiGetObjects returned a different object');
        fetched.set(objectId, row);
        snapshotOf.set(objectId, checkpointRead);
        if (row?.owner?.kind === 'Shared' && !sharedCache.has(objectId)) {
          sharedCache.set(objectId, Object.freeze({ initialSharedVersion: row.owner.initialSharedVersion, type: row.type }));
        }
      });
    }
    const entries = [];
    const skipped = [];
    const lenderRejections = [];
    let sizedCount = 0;
    const tickNodes = new Map(); // every tick, gate or no gate: the tick walk is warm when a route opens
    if (sizing) {
      for (const route of routes) {
        for (const leg of route.sizing?.legs ?? []) {
          if (leg.kind === 'clmm' && !tickNodes.has(leg.object)) {
            tickNodes.set(leg.object, readCetusPoolTickNodes(leg.object, fetched, tickPlans, snapshotOf));
          }
        }
      }
    }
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
      // W68: a route with a sizing model borrows the profit-maximising size from its lender ladder (one candidate);
      // a route without one (or with SUI_MEV_REGISTRY_SIZING=0) keeps its listed fixed amounts.
      let sizes = route.flash.amounts.map((amount) => ({ amount, loans: null, sizing: null, shared: [], owned: [] }));
      if (sizing && route.sizing) {
        const sized = sizeRoute(route, fetched, resolved.inputs, pool, sharedCache, owner, gas, tickNodes);
        for (const row of sized.rejected) lenderRejections.push({ routeId: route.id, ...row });
        if (!sized.ok) {
          skipped.push({ routeId: route.id, reason: sized.reason });
          continue;
        }
        sizedCount += 1;
        sizes = [sized];
      }
      for (const { amount, loans, sizing: sizedTelemetry, shared: lenderShared, owned: lenderOwned } of sizes) {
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
            ...(loans ? { loans } : {}),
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
          ...(sizedTelemetry ? { sizing: sizedTelemetry } : {}),
          // Only the lenders this PTB borrows from are resolved and locked (none for fixed sizes).
          sharedObjects: (lenderShared.length ? mergeSharedRows([...resolved.shared, ...lenderShared]) : resolved.shared).map((row) => [...row]),
          ownedObjects: [...resolved.owned, ...lenderOwned].map((row) => [...row]),
        });
      }
    }
    last = { ticks: last.ticks + 1, routes: routes.length, objectsFetched: fetched.size, candidates: entries.length, sized: sizedCount, skipped, lenderRejections };
    return entries;
  }

  return Object.freeze({
    schema: SUI_CANDIDATE_PRODUCER_SCHEMA,
    packages: registry.packages,
    lenderCalls: registry.lenderCalls ?? new Map(),
    lenderPairs: registry.lenderPairs ?? [],
    produce,
    describe: () => Object.freeze({ schema: SUI_CANDIDATE_PRODUCER_SCHEMA, ...last, sharedObjectsCached: sharedCache.size }),
  });
}
