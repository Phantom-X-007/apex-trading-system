#!/usr/bin/env node
/**
 * APEX W69 (Lane B data) — generator for the sui_mev_bot route registry (SUI_MEV_REGISTRY_FILE).
 *
 * Writes, next to this script (or --out DIR):
 *   sui_route_registry.json             the exact `apex.sui_mev_bot.route_registry.v1` JSON the keeper's loader reads
 *                                       (validated by the bot's own validateSuiRouteRegistry before it is written)
 *   sui_route_registry.provenance.json  every package, object and Move function: role, source, the checkpoint it was
 *                                       read at, the checks it passed; what was left out and why; the owner asks;
 *                                       the SUI_MEV_ALLOWED_PACKAGES value (exactly the registry's package set).
 *                                       Ids that the registry and hints do not use (excluded pools / LSTs, unused
 *                                       lenders, dynamic-field ids) are written in display form only (0x1a4850..74e94)
 *   reviewed_public_ids.json            the exact-value list apex/security_audit.py reads (REVIEWED_PUBLIC_ID_LISTS):
 *                                       per file, every full 0x + 64-hex id in it, so a reviewer sees each one in the diff
 * and, with --fixture FILE, the recorded multiGetObjects rows (the bot's own normalizeGraphqlObject shape) of every
 * object the producer reads, for the offline dry-load test.
 *
 * What the bot supports (sui_live_candidate_producer.mjs + ptb_builder.mjs), and therefore all this file can hold:
 *   - flash loan: DeepBook V3 `pool::borrow_flashloan_<side>` / `return_flashloan_<side>` only (fee 0);
 *   - route kinds `lst` (swap + LST mint / redeem) and `lending` (liquidation + unwind). This generator emits `lst`
 *     routes only: a liquidation route needs a live unhealthy obligation id, which a static file cannot hold;
 *   - stage calls are plain MoveCalls (`$coin`, `{ call }`, `{ object }`, `{ pure }`), so a venue is usable only when
 *     its swap is a public function returning coins / balances (no `vector<Coin>` argument, no transfer-only entry).
 *
 * Venue / protocol coverage (each stage template is checked against the on-chain function signature every run):
 *   - DEX: Cetus CLMM (`pool::flash_swap` + `pool::repay_flash_swap`, the core package, no integrate package).
 *     Turbos (swap router takes `vector<Coin>`), Bluefin, Momentum, Aftermath AMM and DeepBook-as-DEX have no
 *     verified template here and are reported as excluded.
 *   - LST: SpringSui (`liquid_staking::mint` / `redeem`, every LST in the SpringSui on-chain registry), AlphaFi stSUI
 *     (same contract family), Volo vSUI v2 (`stake_pool::stake` / `unstake`), Haedal haSUI (`request_unstake_instant_coin`;
 *     its mint takes a validator address) and Aftermath afSUI (`request_unstake_atomic`; its mint takes a validator
 *     address). Picking a validator is an owner decision, so those two have discount routes only.
 *
 * Sources: the package / object ids in sui_registry_hints.json are discovery HINTS copied from public SDKs (named per
 * hint). Nothing is written unless a read of Sui mainnet agrees: object exists, is shared, has the exact type; the
 * latest package of each lineage comes from `packageVersions`, struct types from `typeOrigins`; every Move function the
 * route calls has the exact parameter and return types the stage passes. Pools are found ON CHAIN (GraphQL `objects` filtered by the
 * exact pool type), not from a venue API.
 *
 * Read-only: GraphQL queries whose root fields are in READ_ROOTS (no mutation, execution or simulation; checked
 * before every request). No key is read; nothing is signed, simulated or sent. Regenerate:
 *   node sui_mev_bot/targets/generate_sui_registry.mjs [--graphql URL] [--min-sui-reserve 10000] [--pools-per-lst 2]
 *        [--out DIR] [--fixture FILE]
 */

import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

import { buildDeepBookLstArbPtb, encodePtb } from '../ptb_builder.mjs';
import { verifySignablePtb } from '../ptb_signer_seam.mjs';
import { normalizeSuiAddress, parseTypeTag } from '../sui_bcs_ptb.mjs';
import { SUI_ROUTE_REGISTRY_SCHEMA, createSuiLiveCandidateProducer, validateSuiRouteRegistry } from '../sui_live_candidate_producer.mjs';
import { decodeClmmPoolSnapshot } from '../sui_pool_snapshot_decoder.mjs';
import { SUI_REGISTRY_LINEAGE_ORIGINALS } from '../sui_registry_onchain_proof.mjs';
import { normalizeGraphqlObject } from '../sui_rpc.mjs';

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
export const REGISTRY_FILE = 'sui_route_registry.json';
export const PROVENANCE_FILE = 'sui_route_registry.provenance.json';
export const PROVENANCE_SCHEMA = 'apex.sui_mev_bot.route_registry_provenance.v1';
export const REGEN_COMMAND = 'node sui_mev_bot/targets/generate_sui_registry.mjs --fixture sui_mev_bot/test/fixtures/sui_route_registry.objects.json';
export const DEFAULT_GRAPHQL_URL = 'https://graphql.mainnet.sui.io/graphql';
export const USER_AGENT = 'apex-target-generator/1.0';
/** Live Sui mainnet GraphQL chainIdentifier (base58 genesis checkpoint digest), as the keeper accepts it. */
export const MAINNET_CHAIN_ID = '4btiuiMPvEENsttpZC7CZ53DruC3MAgfznDbASZ7DR6S';

// Conservative defaults. Each is an OWNER decision, written into provenance.ownerAsks; none raises a keeper cap.
/** Fixed flash-borrow sizes per route (MIST): 10 SUI and 100 SUI. No `sizing` model: routes keep these fixed sizes. */
export const BORROW_AMOUNTS_MIST = Object.freeze(['10000000000', '100000000000']);
/** On-chain profit floor per route (MIST) = the keeper's default SUI_MEV_MAX_GAS_BUDGET_MIST, so a fill covers its gas. */
export const MIN_PROFIT_MIST = '50000000';
/** A DEX pool must hold at least this much SUI on its SUI side (whole SUI) to be listed. */
export const DEFAULT_MIN_SUI_RESERVE = 10_000n;
/** Most liquid pools kept per LST (by SUI reserve). */
export const DEFAULT_POOLS_PER_LST = 2;

const SUI = '0x2::sui::SUI';
const TXC = '&mut 0x2::tx_context::TxContext';
const SYSTEM_STATE = '0x5';
const CLOCK = '0x6';
/** Cetus tick math bounds (sqrt price Q64.64): the widest legal limits, so a swap never stops early on price. */
const CETUS_MIN_SQRT_PRICE = '4295048016';
const CETUS_MAX_SQRT_PRICE = '79226673515401279992447579055';

/**
 * Discovery hints (public SDK constants), kept in sui_registry_hints.json so this script holds no raw ids. Each is a
 * starting point only: the generator re-reads every one on chain and refuses to write anything that does not match.
 */
export const HINTS_FILE = 'sui_registry_hints.json';
export const REVIEWED_IDS_FILE = 'reviewed_public_ids.json';
export const REVIEWED_IDS_SCHEMA = 'apex.reviewed_public_ids.v1';
/** Repo paths of the files the reviewed id list covers (apex/security_audit.py keys its exact-value lists by these). */
export const REVIEWED_ID_PATHS = Object.freeze({
  registry: 'sui_mev_bot/targets/sui_route_registry.json',
  provenance: 'sui_mev_bot/targets/sui_route_registry.provenance.json',
  hints: 'sui_mev_bot/targets/sui_registry_hints.json',
  lineagePins: 'sui_mev_bot/sui_registry_onchain_proof.mjs',
});
export const HINTS = Object.freeze(JSON.parse(fs.readFileSync(path.join(SCRIPT_DIR, HINTS_FILE), 'utf8')).hints);

/** Venues the bot names (PRODUCER_VENUES.dex) that this generator has no verified swap template for. */
export const DEX_EXCLUSIONS = Object.freeze({
  turbos: 'swap_router swaps take vector<Coin<T>>; a registry stage is MoveCalls only (no MakeMoveVec), so no verified template',
  bluefin: 'no Bluefin swap template verified in this generator yet (engineering follow-up)',
  momentum: 'no Momentum swap template verified in this generator yet (engineering follow-up)',
  aftermath: 'Aftermath AMM swaps take a vector-based pool interface; no verified template in this generator',
  deepbook_v3: 'DeepBook V3 is the flash lender; LST/SUI books are not listed in the DeepBook registry',
});

// -----------------------------------------------------------------------------------------------------------------
// Read-only GraphQL
// -----------------------------------------------------------------------------------------------------------------

export const READ_ROOTS = Object.freeze(['chainIdentifier', 'checkpoint', 'object', 'objects', 'multiGetObjects', 'address', 'package', 'packageVersions']);
const FORBIDDEN_RE = /\b(?:mutation|subscription|executeTransaction|executeTransactionBlock|dryRunTransactionBlock|simulateTransaction|devInspectTransactionBlock|verifySignature)\b/i;

/** Refuses any query that is not a plain read of READ_ROOTS (checked before any network I/O). */
export function assertGeneratorReadOnly(query) {
  if (typeof query !== 'string' || !query.trim().startsWith('{') || FORBIDDEN_RE.test(query)) throw new Error('generator query refused (not a plain read)');
  let depth = 0;
  const roots = [];
  for (let i = 0; i < query.length; i += 1) {
    const ch = query[i];
    if (ch === '{') depth += 1;
    else if (ch === '}') depth -= 1;
    else if (depth === 1 && /[A-Za-z_]/.test(ch)) {
      const m = /^([A-Za-z_]\w*)(?:\s*:\s*([A-Za-z_]\w*))?/.exec(query.slice(i));
      roots.push(m[2] ?? m[1]);
      i += m[0].length - 1;
      // skip the argument list of this root
      if (query.slice(i + 1).trimStart().startsWith('(')) {
        let p = 0;
        let j = query.indexOf('(', i);
        for (; j < query.length; j += 1) {
          if (query[j] === '(') p += 1;
          else if (query[j] === ')' && (p -= 1) === 0) break;
        }
        i = j;
      }
    }
  }
  if (depth !== 0 || roots.length === 0 || roots.some((r) => !READ_ROOTS.includes(r))) throw new Error('generator query refused (root field)');
  return roots;
}

export function createGraphqlReader({ url = DEFAULT_GRAPHQL_URL, fetchImpl = globalThis.fetch, timeoutMs = 45_000 } = {}) {
  let requests = 0;
  async function gql(query, variables = undefined) {
    assertGeneratorReadOnly(query);
    let last;
    for (let attempt = 0; attempt < 4; attempt += 1) {
      try {
        requests += 1;
        const res = await fetchImpl(url, {
          method: 'POST',
          headers: { 'content-type': 'application/json', 'user-agent': USER_AGENT },
          credentials: 'omit',
          body: JSON.stringify(variables ? { query, variables } : { query }),
          signal: AbortSignal.timeout(timeoutMs),
        });
        const body = await res.json();
        if (!res.ok || body.errors) throw new Error(`GraphQL ${res.status}: ${JSON.stringify(body.errors ?? '').slice(0, 300)}`);
        return body.data;
      } catch (err) {
        last = err;
        await new Promise((r) => setTimeout(r, 750 * (attempt + 1)));
      }
    }
    throw last;
  }
  return { gql, stats: () => ({ requests }) };
}

// -----------------------------------------------------------------------------------------------------------------
// Helpers
// -----------------------------------------------------------------------------------------------------------------

const addr = (value) => normalizeSuiAddress(String(value));
/** Canonical type / signature text: every 0x address in long form, no spaces after commas. */
export function canon(text) {
  return String(text).replace(/0x[0-9a-fA-F]{1,64}/g, (m) => normalizeSuiAddress(m)).replace(/,\s+/g, ',').trim();
}
const sameType = (a, b) => canon(a) === canon(b);
const typeParams = (repr) => {
  const ast = parseTypeTag(repr);
  const render = (t) => (t.kind === 'struct'
    ? `${addr(t.address)}::${t.module}::${t.name}${t.typeParams?.length ? `<${t.typeParams.map(render).join(', ')}>` : ''}`
    : t.kind === 'vector' ? `vector<${render(t.inner)}>` : t.name);
  return ast.typeParams.map(render);
};
const structHead = (repr) => {
  const ast = parseTypeTag(repr);
  return { pkg: addr(ast.address), module: ast.module, name: ast.name };
};
const SUI_CANON = canon(SUI);
/** A Move `TypeName` as GraphQL json renders it: a bare `addr::module::Name` string (or `{ name }`). */
const typeNameJson = (t) => { const v = typeof t === 'string' ? t : t?.name; if (typeof v !== 'string') throw new Error('TypeName json'); return v.startsWith('0x') ? v : `0x${v}`; };
const short = (id) => addr(id).slice(2, 8);

const OBJECT_FIELDS = 'address version digest owner { __typename ... on Shared { initialSharedVersion } ... on AddressOwner { address { address } } } asMoveObject { contents { type { repr } json } }';

export function createChainReader(reader) {
  const { gql } = reader;
  const objectCache = new Map();
  async function objects(ids) {
    const want = [...new Set(ids.map(addr))].filter((id) => !objectCache.has(id));
    for (let i = 0; i < want.length; i += 50) {
      const keys = want.slice(i, i + 50).map((a) => ({ address: a }));
      const data = await gql(`{ multiGetObjects(keys: ${JSON.stringify(keys).replace(/"address"/g, 'address')}) { ${OBJECT_FIELDS} } }`);
      data.multiGetObjects.forEach((raw, j) => objectCache.set(keys[j].address, raw ? { raw, row: normalizeGraphqlObject(raw) } : null));
    }
    return new Map(ids.map((id) => [addr(id), objectCache.get(addr(id)) ?? null]));
  }
  async function object(id) {
    return (await objects([id])).get(addr(id));
  }
  async function objectsByType(type, max = 200) {
    const out = [];
    let after = null;
    do {
      const data = await gql(`{ objects(first: 50${after ? `, after: ${JSON.stringify(after)}` : ''}, filter: { type: ${JSON.stringify(type)} }) { nodes { ${OBJECT_FIELDS} } pageInfo { hasNextPage endCursor } } }`);
      for (const raw of data.objects.nodes) {
        const row = normalizeGraphqlObject(raw);
        objectCache.set(row.objectId, { raw, row });
        out.push(row);
      }
      after = data.objects.pageInfo.hasNextPage ? data.objects.pageInfo.endCursor : null;
    } while (after && out.length < max);
    return out;
  }
  async function dynamicFields(parent, max = 2000) {
    const out = [];
    let after = null;
    do {
      const data = await gql(`{ address(address: ${JSON.stringify(addr(parent))}) { dynamicFields(first: 50${after ? `, after: ${JSON.stringify(after)}` : ''}) { nodes { address name { json type { repr } } value { __typename ... on MoveValue { type { repr } json } } } pageInfo { hasNextPage endCursor } } } }`);
      const page = data.address?.dynamicFields;
      if (!page) break;
      out.push(...page.nodes);
      after = page.pageInfo.hasNextPage ? page.pageInfo.endCursor : null;
    } while (after && out.length < max);
    return out;
  }
  async function lineage(pkg) {
    const out = [];
    let after = null;
    do {
      const data = await gql(`{ packageVersions(address: ${JSON.stringify(addr(pkg))}, first: 50${after ? `, after: ${JSON.stringify(after)}` : ''}) { nodes { address version } pageInfo { hasNextPage endCursor } } }`);
      out.push(...data.packageVersions.nodes.map((n) => ({ address: addr(n.address), version: Number(n.version) })));
      after = data.packageVersions.pageInfo.hasNextPage ? data.packageVersions.pageInfo.endCursor : null;
    } while (after);
    if (!out.length) throw new Error(`package ${pkg} has no versions on chain`);
    out.sort((a, b) => a.version - b.version);
    return { original: out[0].address, latest: out.at(-1).address, latestVersion: out.at(-1).version, versions: out };
  }
  async function typeOrigins(pkg) {
    const data = await gql(`{ package(address: ${JSON.stringify(addr(pkg))}) { typeOrigins { module struct definingId } } }`);
    return new Map(data.package.typeOrigins.map((t) => [`${t.module}::${t.struct}`, addr(t.definingId)]));
  }
  async function fn(pkg, module, name) {
    const data = await gql(`{ package(address: ${JSON.stringify(addr(pkg))}) { module(name: ${JSON.stringify(module)}) { function(name: ${JSON.stringify(name)}) { visibility isEntry parameters { repr } return { repr } } } } }`);
    return data.package?.module?.function ?? null;
  }
  async function disassembly(pkg, module) {
    const data = await gql(`{ package(address: ${JSON.stringify(addr(pkg))}) { module(name: ${JSON.stringify(module)}) { disassembly } } }`);
    return data.package?.module?.disassembly ?? '';
  }
  return { objects, object, objectsByType, dynamicFields, lineage, typeOrigins, fn, disassembly, objectCache };
}

// -----------------------------------------------------------------------------------------------------------------
// Verification records
// -----------------------------------------------------------------------------------------------------------------

function createLedger(checkpoint, verifiedOn) {
  const packages = new Map();
  const objects = new Map();
  const functions = new Map();
  const excluded = [];
  const hints = [];
  return {
    packages, objects, functions, excluded, hints,
    hint(protocol, field, id, check) { hints.push({ protocol, field, id: addr(id), check }); },
    pkg(row) {
      const prev = packages.get(row.address);
      packages.set(row.address, prev ? { ...prev, ...row, roles: [...new Set([...(prev.roles ?? []), ...(row.roles ?? [])])] } : { ...row, checkpoint, verifiedOn });
    },
    obj(id, row) {
      const key = addr(id);
      const prev = objects.get(key);
      objects.set(key, prev ? { ...prev, usedBy: [...new Set([...(prev.usedBy ?? []), ...(row.usedBy ?? [])])], checks: [...new Set([...prev.checks, ...row.checks])] } : { address: key, ...row, checkpoint, verifiedOn });
    },
    use(id, routeId) {
      const row = objects.get(addr(id));
      if (row) row.usedBy = [...new Set([...(row.usedBy ?? []), routeId])];
    },
    fn(target, row) { functions.set(target, { target, ...row, checkpoint, verifiedOn }); },
    exclude(row) { excluded.push(row); },
  };
}

function sharedOf(found, expectType, label) {
  if (!found) throw new Error(`${label}: object not found`);
  const { row } = found;
  if (row.owner.kind !== 'Shared') throw new Error(`${label}: not a shared object (${row.owner.kind})`);
  if (expectType && !sameType(row.type, expectType)) throw new Error(`${label}: type ${row.type} != expected ${expectType}`);
  return row;
}

function pausedFlags(json) {
  const hits = [];
  const walk = (v, p, depth) => {
    if (!v || typeof v !== 'object' || depth > 3) return;
    for (const [k, x] of Object.entries(v)) {
      if (/pause/i.test(k) && x === true) hits.push(`${p}${k}`);
      else if (typeof x === 'object') walk(x, `${p}${k}.`, depth + 1);
    }
  };
  walk(json, '', 0);
  return hits;
}

/**
 * Checks one Move function on chain: public (not entry-only), exact parameter and return types. `params` / `returns`
 * use the bytecode's own (original-id) spelling; `$0`.. are the function's type parameters.
 */
async function verifyFunction(chain, ledger, { pkg, module, name, params, returns, role }) {
  const target = `${addr(pkg)}::${module}::${name}`;
  const f = await chain.fn(pkg, module, name);
  if (!f) throw new Error(`${target}: function not found`);
  if (f.visibility !== 'PUBLIC') throw new Error(`${target}: visibility ${f.visibility}`);
  const got = f.parameters.map((p) => canon(p.repr));
  const want = params.map(canon);
  if (got.length !== want.length || got.some((g, i) => g !== want[i])) throw new Error(`${target}: parameters ${JSON.stringify(got)} != ${JSON.stringify(want)}`);
  const gotR = f.return.map((r) => canon(r.repr));
  const wantR = returns.map(canon);
  if (gotR.length !== wantR.length || gotR.some((g, i) => g !== wantR[i])) throw new Error(`${target}: returns ${JSON.stringify(gotR)} != ${JSON.stringify(wantR)}`);
  ledger.fn(target, { role, visibility: f.visibility, isEntry: f.isEntry, parameters: f.parameters.map((p) => p.repr), returns: f.return.map((r) => r.repr) });
  return target;
}

// -----------------------------------------------------------------------------------------------------------------
// DeepBook V3 flash lender
// -----------------------------------------------------------------------------------------------------------------

async function discoverDeepBook(chain, ledger) {
  const lin = await chain.lineage(HINTS.deepbook.package);
  const origins = await chain.typeOrigins(lin.latest);
  const poolDef = origins.get('pool::Pool');
  const registryType = `${origins.get('registry::Registry')}::registry::Registry`;
  ledger.hint('deepbook', 'package', HINTS.deepbook.package, `package lineage ${lin.original}: ${lin.versions.length} versions, latest v${lin.latestVersion} ${lin.latest}`);
  ledger.pkg({ address: lin.latest, role: 'deepbook-v3-latest', version: lin.latestVersion, original: lin.original, source: `${HINTS.deepbook.source}; packageVersions(${lin.original}) on chain` });
  const DB = lin.original;
  const borrow = await verifyFunction(chain, ledger, {
    pkg: lin.latest, module: 'pool', name: 'borrow_flashloan_base', role: 'flash-borrow',
    params: [`&mut ${DB}::pool::Pool<$0, $1>`, 'u64', TXC], returns: ['0x2::coin::Coin<$0>', `${DB}::vault::FlashLoan`],
  });
  const repay = await verifyFunction(chain, ledger, {
    pkg: lin.latest, module: 'pool', name: 'return_flashloan_base', role: 'flash-repay',
    params: [`&mut ${DB}::pool::Pool<$0, $1>`, '0x2::coin::Coin<$0>', `${DB}::vault::FlashLoan`], returns: [],
  });
  for (const side of ['quote']) {
    await verifyFunction(chain, ledger, { pkg: lin.latest, module: 'pool', name: `borrow_flashloan_${side}`, role: 'flash-borrow', params: [`&mut ${DB}::pool::Pool<$0, $1>`, 'u64', TXC], returns: ['0x2::coin::Coin<$1>', `${DB}::vault::FlashLoan`] });
    await verifyFunction(chain, ledger, { pkg: lin.latest, module: 'pool', name: `return_flashloan_${side}`, role: 'flash-repay', params: [`&mut ${DB}::pool::Pool<$0, $1>`, '0x2::coin::Coin<$1>', `${DB}::vault::FlashLoan`], returns: [] });
  }
  // Registry -> versioned RegistryInner -> pools Bag (PoolKey -> pool ID).
  const registry = sharedOf(await chain.object(HINTS.deepbook.registry), registryType, 'deepbook registry');
  ledger.hint('deepbook', 'registry', registry.objectId, `shared ${registry.type}`);
  ledger.obj(registry.objectId, { role: 'deepbook-v3-registry', type: registry.type, source: HINTS.deepbook.source, checks: ['shared', `type=${registry.type}`] });
  const innerFields = await chain.dynamicFields(registry.json.inner.id);
  const regInner = innerFields.find((f) => /::registry::RegistryInner$/.test(f.value?.type?.repr ?? ''));
  if (!regInner) throw new Error('deepbook RegistryInner not found');
  const bagId = regInner.value.json.pools.id;
  const entries = await chain.dynamicFields(bagId);
  const suiPools = entries.map((e) => ({ base: typeNameJson(e.name.json.base), quote: typeNameJson(e.name.json.quote), poolId: addr(e.value.json) }))
    .filter((p) => canon(p.base) === SUI_CANON || canon(p.quote) === SUI_CANON);
  const fetched = await chain.objects(suiPools.map((p) => p.poolId));
  const lenders = [];
  for (const p of suiPools) {
    const label = `deepbook pool ${short(p.poolId)}`;
    try {
      const expect = `${poolDef}::pool::Pool<${canon(p.base)}, ${canon(p.quote)}>`;
      const row = sharedOf(fetched.get(p.poolId), expect, label);
      const fields = await chain.dynamicFields(row.json.inner.id);
      const inner = fields.find((f) => /::pool::PoolInner</.test(f.value?.type?.repr ?? ''));
      if (!inner) throw new Error(`${label}: PoolInner missing`);
      const j = inner.value.json;
      const allowed = (j.allowed_versions?.contents ?? []).map(Number);
      if (!allowed.includes(lin.latestVersion)) throw new Error(`${label}: allowed_versions ${allowed} lacks v${lin.latestVersion}`);
      if (j.registered_pool !== true) throw new Error(`${label}: registered_pool false`);
      const side = canon(p.base) === SUI_CANON ? 'base' : 'quote';
      const vaultSui = BigInt(j.vault[`${side}_balance`]);
      lenders.push({ poolId: p.poolId, baseType: canon(p.base), quoteType: canon(p.quote), side, vaultSui, isv: row.owner.initialSharedVersion, type: row.type, innerField: addr(inner.address) });
      ledger.obj(p.poolId, {
        role: 'deepbook-v3-flash-pool', type: row.type, source: `DeepBook registry ${short(registry.objectId)} pools bag (PoolKey ${p.base.split('::').slice(1).join('::')}/${p.quote.split('::').slice(1).join('::')}); verified on chain`,
        checks: ['shared', `initialSharedVersion=${row.owner.initialSharedVersion}`, `type=${row.type}`, `PoolInner allowed_versions=[${allowed}] includes latest v${lin.latestVersion}`, 'registered_pool=true', `vault.${side}_balance=${vaultSui} MIST SUI`, 'flash fee: DeepBook V3 flash loans carry no fee (return_flashloan takes exactly the borrowed coin)'],
        flash: { side, vaultSuiMist: vaultSui.toString(), poolInnerField: addr(inner.address) },
      });
    } catch (err) {
      ledger.exclude({ kind: 'flash-lender', venue: 'deepbook_v3', object: p.poolId, reason: err.message });
    }
  }
  lenders.sort((a, b) => (b.vaultSui > a.vaultSui ? 1 : b.vaultSui < a.vaultSui ? -1 : 0));
  return { packageId: lin.latest, version: lin.latestVersion, lenders, targets: [borrow, repay], registryPoolCount: entries.length };
}

// -----------------------------------------------------------------------------------------------------------------
// Cetus CLMM (swap venue)
// -----------------------------------------------------------------------------------------------------------------

async function discoverCetus(chain, ledger) {
  const lin = await chain.lineage(HINTS.cetus.package);
  const origins = await chain.typeOrigins(lin.latest);
  const C = lin.original;
  const poolDef = origins.get('pool::Pool');
  const configType = `${origins.get('config::GlobalConfig')}::config::GlobalConfig`;
  const configs = await chain.objectsByType(configType, 5);
  if (configs.length !== 1 || configs[0].objectId !== addr(HINTS.cetus.globalConfig)) throw new Error(`cetus GlobalConfig: ${configs.length} objects of ${configType}; expected exactly the SDK's`);
  const config = sharedOf(await chain.object(configs[0].objectId), configType, 'cetus GlobalConfig');
  // Version gate: the latest package's checked_package_version must accept config.package_version.
  const dis = await chain.disassembly(lin.latest, 'config');
  const m = /public checked_package_version\(Arg0: &GlobalConfig\) \{\s*B0:\s*0: LdConst\[\d+\]\(u64: (\d+)\)\s*1: MoveLoc\[0\]\(Arg0: &GlobalConfig\)\s*2: ImmBorrowField\[\d+\]\(GlobalConfig\.package_version: u64\)\s*3: ReadRef\s*4: Ge/.exec(dis);
  if (!m) throw new Error('cetus: checked_package_version shape changed; refusing to guess the version gate');
  const gate = BigInt(m[1]);
  const cfgVersion = BigInt(config.json.package_version);
  if (!(gate >= cfgVersion)) throw new Error(`cetus: package gate ${gate} < GlobalConfig.package_version ${cfgVersion}`);
  ledger.hint('cetus', 'package', HINTS.cetus.package, `package lineage ${C}: latest v${lin.latestVersion} ${lin.latest}`);
  ledger.hint('cetus', 'globalConfig', config.objectId, `shared ${config.type}, the only object of that type`);
  ledger.pkg({ address: lin.latest, role: 'cetus-clmm-latest', version: lin.latestVersion, original: C, source: `${HINTS.cetus.source}; packageVersions(${C}) on chain (the SDK's published_at is older)` });
  ledger.obj(config.objectId, {
    role: 'cetus-global-config', type: config.type, source: `${HINTS.cetus.source}; the only object of type ${configType} on chain`,
    checks: ['shared', `initialSharedVersion=${config.owner.initialSharedVersion}`, `type=${config.type}`, `package_version=${cfgVersion}; latest package checked_package_version accepts it (${gate} >= ${cfgVersion})`],
  });
  const feeTiers = new Map((config.json.fee_tiers?.contents ?? []).map((e) => [String(e.value.tick_spacing), String(e.value.fee_rate)]));
  const flashSwap = await verifyFunction(chain, ledger, {
    pkg: lin.latest, module: 'pool', name: 'flash_swap', role: 'dex-swap',
    params: [`&${C}::config::GlobalConfig`, `&mut ${C}::pool::Pool<$0, $1>`, 'bool', 'bool', 'u64', 'u128', '&0x2::clock::Clock'],
    returns: ['0x2::balance::Balance<$0>', '0x2::balance::Balance<$1>', `${C}::pool::FlashSwapReceipt<$0, $1>`],
  });
  const repaySwap = await verifyFunction(chain, ledger, {
    pkg: lin.latest, module: 'pool', name: 'repay_flash_swap', role: 'dex-swap',
    params: [`&${C}::config::GlobalConfig`, `&mut ${C}::pool::Pool<$0, $1>`, '0x2::balance::Balance<$0>', '0x2::balance::Balance<$1>', `${C}::pool::FlashSwapReceipt<$0, $1>`],
    returns: [],
  });
  return { packageId: lin.latest, version: lin.latestVersion, poolDef, config, feeTiers, flashSwap, repaySwap };
}

/** Every Cetus pool pairing `lst` with SUI (both coin orders), verified and ranked by SUI reserve. */
async function cetusPoolsFor(chain, ledger, cetus, lst, { minSuiReserve, keep }) {
  const found = [];
  for (const [a, b] of [[lst.coinType, SUI_CANON], [SUI_CANON, lst.coinType]]) {
    found.push(...await chain.objectsByType(`${cetus.poolDef}::pool::Pool<${a}, ${b}>`, 200));
  }
  const ok = [];
  for (const row of found) {
    const label = `cetus pool ${short(row.objectId)} (${lst.symbol}/SUI)`;
    try {
      const [ta, tb] = typeParams(row.type);
      const suiIsA = canon(ta) === SUI_CANON;
      if (!suiIsA && canon(tb) !== SUI_CANON) throw new Error('no SUI side');
      if (row.owner.kind !== 'Shared') throw new Error('not shared');
      const snap = decodeClmmPoolSnapshot(row, { venue: 'cetus', expectedObjectId: row.objectId });
      const reserveSui = suiIsA ? snap.reserveA : snap.reserveB;
      const reserveLst = suiIsA ? snap.reserveB : snap.reserveA;
      const tier = cetus.feeTiers.get(String(snap.tickSpacing));
      if (tier !== snap.feePpm.toString()) throw new Error(`fee ${snap.feePpm} is not GlobalConfig's tier for tick_spacing ${snap.tickSpacing} (${tier ?? 'none'})`);
      if (snap.liquidity === 0n) throw new Error('active liquidity 0');
      if (reserveSui < minSuiReserve * 1_000_000_000n) throw new Error(`SUI reserve ${reserveSui} MIST < ${minSuiReserve} SUI`);
      ok.push({ row, snap, suiIsA, reserveSui, reserveLst, coinA: canon(ta), coinB: canon(tb) });
    } catch (err) {
      ledger.exclude({ kind: 'dex-pool', venue: 'cetus', lst: lst.symbol, object: row.objectId, reason: err.message });
    }
  }
  ok.sort((x, y) => (y.reserveSui > x.reserveSui ? 1 : y.reserveSui < x.reserveSui ? -1 : 0));
  for (const extra of ok.slice(keep)) {
    ledger.exclude({ kind: 'dex-pool', venue: 'cetus', lst: lst.symbol, object: extra.row.objectId, reason: `liquid, but not among the ${keep} deepest ${lst.symbol}/SUI pools (SUI reserve ${extra.reserveSui} MIST)` });
  }
  const kept = ok.slice(0, keep);
  for (const p of kept) {
    ledger.obj(p.row.objectId, {
      role: 'cetus-clmm-pool', type: p.row.type, source: `on-chain objects(filter: type ${cetus.poolDef.slice(0, 10)}..::pool::Pool<${lst.symbol}, SUI> both orders)`,
      checks: ['shared', `initialSharedVersion=${p.row.owner.initialSharedVersion}`, `type=${p.row.type}`, 'decodeClmmPoolSnapshot(venue cetus): is_pause=false',
        `fee_rate=${p.snap.feePpm} ppm matches GlobalConfig fee tier for tick_spacing ${p.snap.tickSpacing}`, `liquidity=${p.snap.liquidity}`,
        `reserve SUI=${p.reserveSui} MIST, ${lst.symbol}=${p.reserveLst} (>= ${minSuiReserve} SUI)`, `current_sqrt_price=${p.snap.sqrtPriceX64}`],
    });
  }
  return { discovered: found.length, kept };
}

// -----------------------------------------------------------------------------------------------------------------
// LST protocols
// -----------------------------------------------------------------------------------------------------------------

function objArg(id, mutable) { return { object: addr(id), mutable }; }

async function systemAndClock(chain, ledger) {
  const m = await chain.objects([SYSTEM_STATE, CLOCK]);
  const sys = sharedOf(m.get(addr(SYSTEM_STATE)), '0x3::sui_system::SuiSystemState', 'SuiSystemState');
  const clock = sharedOf(m.get(addr(CLOCK)), '0x2::clock::Clock', 'Clock');
  ledger.obj(sys.objectId, { role: 'sui-system-state', type: sys.type, source: 'Sui framework (0x5)', checks: ['shared', `type=${sys.type}`] });
  ledger.obj(clock.objectId, { role: 'clock', type: clock.type, source: 'Sui framework (0x6)', checks: ['shared', `type=${clock.type}`] });
  return { sys, clock };
}

/** SpringSui-family LSTs (SpringSui registry; AlphaFi stSUI uses the same contract). */
async function springFamily(chain, ledger, { protocol, hint, lstRows }) {
  const lin = await chain.lineage(hint.package);
  const L = lin.original;
  const origins = await chain.typeOrigins(lin.latest);
  const lsiDef = origins.get('liquid_staking::LiquidStakingInfo');
  ledger.hint(protocol, 'package', hint.package, `package lineage ${L}: latest v${lin.latestVersion} ${lin.latest}; mint / redeem verified`);
  ledger.pkg({ address: lin.latest, role: `${protocol}-latest`, version: lin.latestVersion, original: L, source: `${hint.source}; packageVersions(${L}) on chain` });
  const mint = await verifyFunction(chain, ledger, {
    pkg: lin.latest, module: 'liquid_staking', name: 'mint', role: 'lst-mint',
    params: [`&mut ${L}::liquid_staking::LiquidStakingInfo<$0>`, '&mut 0x3::sui_system::SuiSystemState', `0x2::coin::Coin<${SUI}>`, TXC], returns: ['0x2::coin::Coin<$0>'],
  });
  const redeem = await verifyFunction(chain, ledger, {
    pkg: lin.latest, module: 'liquid_staking', name: 'redeem', role: 'lst-redeem',
    params: [`&mut ${L}::liquid_staking::LiquidStakingInfo<$0>`, '0x2::coin::Coin<$0>', '&mut 0x3::sui_system::SuiSystemState', TXC], returns: [`0x2::coin::Coin<${SUI}>`],
  });
  const out = [];
  const fetched = await chain.objects(lstRows.map((r) => r.lsiId));
  for (const r of lstRows) {
    try {
      const expect = `${lsiDef}::liquid_staking::LiquidStakingInfo<${r.coinType}>`;
      const row = sharedOf(fetched.get(addr(r.lsiId)), expect, `${protocol} LiquidStakingInfo ${short(r.lsiId)}`);
      const totalSui = BigInt(row.json?.storage?.total_sui_supply ?? 0);
      const supply = BigInt(row.json?.lst_treasury_cap?.total_supply?.value ?? 0);
      if (totalSui === 0n || supply === 0n) throw new Error('empty LST (total_sui_supply or LST supply is 0)');
      const paused = pausedFlags(row.json);
      if (paused.length) throw new Error(`paused: ${paused.join(', ')}`);
      const symbol = r.coinType.split('::').at(-1);
      const sysId = addr(SYSTEM_STATE);
      out.push({
        protocol, coinType: r.coinType, symbol, packageId: lin.latest,
        objects: [[row.objectId, row.type]],
        mint: { inputType: SUI, outputType: r.coinType, calls: [{ target: mint, typeArgs: [r.coinType], args: [objArg(row.objectId, true), objArg(sysId, true), '$coin'] }] },
        redeem: { inputType: r.coinType, outputType: SUI, calls: [{ target: redeem, typeArgs: [r.coinType], args: [objArg(row.objectId, true), '$coin', objArg(sysId, true)] }] },
        record: () => ledger.obj(row.objectId, {
          role: `${protocol}-liquid-staking-info`, type: row.type, source: r.source,
          checks: ['shared', `initialSharedVersion=${row.owner.initialSharedVersion}`, `type=${row.type}`, `storage.total_sui_supply=${totalSui}`, `lst supply=${supply}`, 'no pause flag set'],
        }),
      });
    } catch (err) {
      ledger.exclude({ kind: 'lst', protocol, coinType: r.coinType, object: r.lsiId, reason: err.message });
    }
  }
  return out;
}

async function discoverLsts(chain, ledger) {
  const lsts = [];
  // SpringSui: every LST in the on-chain registry table (coin type -> LiquidStakingInfo id).
  try {
    const rows = (await chain.dynamicFields(HINTS.spring_sui.registryTable)).map((f) => ({
      coinType: canon(typeNameJson(f.name.json)), lsiId: addr(f.value.json.liquid_staking_info_id),
      source: `SpringSui registry table ${short(HINTS.spring_sui.registryTable)} (${HINTS.spring_sui.source}); verified on chain`,
    }));
    if (!rows.length) throw new Error('SpringSui registry table is empty');
    ledger.hint('spring_sui', 'registryTable', HINTS.spring_sui.registryTable, `${rows.length} registry entries (coin type -> LiquidStakingInfo) read`);
    lsts.push(...await springFamily(chain, ledger, { protocol: 'spring_sui', hint: HINTS.spring_sui, lstRows: rows }));
  } catch (err) {
    ledger.exclude({ kind: 'lst-protocol', protocol: 'spring_sui', reason: err.message });
  }
  // AlphaFi stSUI: the LiquidStakingInfo<STSUI> found by type.
  try {
    const lin = await chain.lineage(HINTS.alphafi.package);
    const def = (await chain.typeOrigins(lin.latest)).get('liquid_staking::LiquidStakingInfo');
    const found = await chain.objectsByType(`${def}::liquid_staking::LiquidStakingInfo<${HINTS.alphafi.coinType}>`, 5);
    if (found.length !== 1) throw new Error(`${found.length} LiquidStakingInfo<STSUI> objects`);
    ledger.hint('alphafi', 'coinType', HINTS.alphafi.coinType.split('::')[0], `coin package of ${found[0].type}`);
    lsts.push(...await springFamily(chain, ledger, { protocol: 'alphafi', hint: HINTS.alphafi, lstRows: [{ coinType: canon(HINTS.alphafi.coinType), lsiId: found[0].objectId, source: `${HINTS.alphafi.source}; the only LiquidStakingInfo<STSUI>` }] }));
  } catch (err) {
    ledger.exclude({ kind: 'lst-protocol', protocol: 'alphafi', reason: err.message });
  }
  // Haedal haSUI: instant unstake only (its stake call takes a validator address).
  try {
    const H = addr(HINTS.haedal.package);
    const lin = await chain.lineage(H);
    const def = (await chain.typeOrigins(lin.latest)).get('staking::Staking');
    const found = await chain.objectsByType(`${def}::staking::Staking`, 5);
    if (found.length !== 1) throw new Error(`${found.length} Staking objects`);
    const staking = sharedOf(await chain.object(found[0].objectId), `${def}::staking::Staking`, 'haedal Staking');
    const paused = pausedFlags(staking.json);
    const coinType = canon(`${H}::hasui::HASUI`);
    ledger.hint('haedal', 'package', H, `package lineage ${lin.original}: latest v${lin.latestVersion} ${lin.latest}; Staking ${staking.objectId}`);
    ledger.pkg({ address: lin.latest, role: 'haedal-latest', version: lin.latestVersion, original: lin.original, source: `${HINTS.haedal.source}; packageVersions on chain` });
    const redeem = await verifyFunction(chain, ledger, {
      pkg: lin.latest, module: 'staking', name: 'request_unstake_instant_coin', role: 'lst-redeem',
      params: ['&mut 0x3::sui_system::SuiSystemState', `&mut ${lin.original}::staking::Staking`, `0x2::coin::Coin<${coinType}>`, TXC], returns: [`0x2::coin::Coin<${SUI}>`],
    });
    if (paused.some((p) => /unstake/i.test(p))) throw new Error(`unstake paused: ${paused.join(', ')}`);
    lsts.push({
      protocol: 'haedal', coinType, symbol: 'HASUI', packageId: lin.latest, objects: [[staking.objectId, staking.type]],
      mint: null, mintExcluded: 'staking::request_stake_coin takes a validator address; choosing one is an owner decision',
      redeem: { inputType: coinType, outputType: SUI, calls: [{ target: redeem, typeArgs: [], args: [objArg(SYSTEM_STATE, true), objArg(staking.objectId, true), '$coin'] }] },
      record: () => ledger.obj(staking.objectId, { role: 'haedal-staking', type: staking.type, source: `${HINTS.haedal.source}; the only ${def.slice(0, 10)}..::staking::Staking`, checks: ['shared', `initialSharedVersion=${staking.owner.initialSharedVersion}`, `type=${staking.type}`, `pause flags set: ${paused.length ? paused.join(', ') : 'none'}`] }),
    });
  } catch (err) {
    ledger.exclude({ kind: 'lst-protocol', protocol: 'haedal', reason: err.message });
  }
  // Volo vSUI v2: StakePool + Metadata<CERT>, stake / unstake.
  try {
    const lin = await chain.lineage(HINTS.volo.package);
    const V = lin.original;
    const origins = await chain.typeOrigins(lin.latest);
    const poolType = `${origins.get('stake_pool::StakePool')}::stake_pool::StakePool`;
    const coinType = canon(`${origins.get('cert::CERT')}::cert::CERT`);
    const metaType = `${origins.get('cert::Metadata')}::cert::Metadata<${coinType}>`;
    const pools = await chain.objectsByType(poolType, 5);
    const metas = await chain.objectsByType(metaType, 5);
    if (pools.length !== 1 || metas.length !== 1) throw new Error(`${pools.length} StakePool / ${metas.length} Metadata<CERT> objects`);
    const pool = sharedOf(await chain.object(pools[0].objectId), poolType, 'volo StakePool');
    const meta = sharedOf(await chain.object(metas[0].objectId), metaType, 'volo Metadata');
    // Pause gate, read from the bytecode: stake / unstake call manage::check_not_paused on StakePool.manage only; the
    // ValidatorPool's own Manage is created paused by manage::new and validator_pool never checks it (check_version only).
    const sp = await chain.disassembly(lin.latest, 'stake_pool');
    const vp = await chain.disassembly(lin.latest, 'validator_pool');
    const body = (name) => { const i = sp.indexOf(`public ${name}(`); return i < 0 ? '' : sp.slice(i, sp.indexOf('\n}\n', i)); };
    if (!['stake', 'unstake'].every((n) => /Call manage::check_not_paused\(&Manage\)/.test(body(n)))) throw new Error('stake/unstake no longer gate on StakePool.manage; refusing to guess the pause rule');
    if (/check_not_paused/.test(vp)) throw new Error('validator_pool now checks its own pause flag; refusing to guess');
    if (pool.json?.manage?.paused !== false) throw new Error(`StakePool.manage.paused=${pool.json?.manage?.paused}`);
    const paused = pausedFlags(pool.json);
    ledger.hint('volo', 'package', HINTS.volo.package, `package lineage ${V}: latest v${lin.latestVersion} ${lin.latest}`);
    ledger.pkg({ address: lin.latest, role: 'volo-latest', version: lin.latestVersion, original: V, source: `${HINTS.volo.source}; packageVersions on chain` });
    const common = [`&mut ${V}::stake_pool::StakePool`, `&mut ${V}::cert::Metadata<${V}::cert::CERT>`, '&mut 0x3::sui_system::SuiSystemState'];
    const stake = await verifyFunction(chain, ledger, { pkg: lin.latest, module: 'stake_pool', name: 'stake', role: 'lst-mint', params: [...common, `0x2::coin::Coin<${SUI}>`, TXC], returns: [`0x2::coin::Coin<${V}::cert::CERT>`] });
    const unstake = await verifyFunction(chain, ledger, { pkg: lin.latest, module: 'stake_pool', name: 'unstake', role: 'lst-redeem', params: [...common, `0x2::coin::Coin<${V}::cert::CERT>`, TXC], returns: [`0x2::coin::Coin<${SUI}>`] });
    const args = [objArg(pool.objectId, true), objArg(meta.objectId, true), objArg(SYSTEM_STATE, true), '$coin'];
    lsts.push({
      protocol: 'volo', coinType, symbol: 'CERT', packageId: lin.latest, objects: [[pool.objectId, pool.type], [meta.objectId, meta.type]],
      mint: { inputType: SUI, outputType: coinType, calls: [{ target: stake, typeArgs: [], args }] },
      redeem: { inputType: coinType, outputType: SUI, calls: [{ target: unstake, typeArgs: [], args }] },
      record: () => {
        ledger.obj(pool.objectId, { role: 'volo-stake-pool', type: pool.type, source: `${HINTS.volo.source}; the only ${poolType}`, checks: ['shared', `initialSharedVersion=${pool.owner.initialSharedVersion}`, `type=${pool.type}`, `manage.paused=false, manage.version=${pool.json.manage.version}`, `stake/unstake call manage::check_not_paused on StakePool.manage (disassembly); other pause flags read but never checked by them: ${paused.join(', ') || 'none'}`] });
        ledger.obj(meta.objectId, { role: 'volo-cert-metadata', type: meta.type, source: `the only ${metaType} on chain`, checks: ['shared', `initialSharedVersion=${meta.owner.initialSharedVersion}`, `type=${meta.type}`] });
      },
    });
  } catch (err) {
    ledger.exclude({ kind: 'lst-protocol', protocol: 'volo', reason: err.message });
  }
  // Aftermath afSUI: atomic unstake only (its stake call takes a validator address).
  try {
    const lin = await chain.lineage(HINTS.aftermath.package);
    const AF = lin.original;
    const origins = await chain.typeOrigins(lin.latest);
    const vaultType = `${origins.get('staked_sui_vault::StakedSuiVault')}::staked_sui_vault::StakedSuiVault`;
    const coinType = canon(`${HINTS.aftermath.afsuiPackage}::afsui::AFSUI`);
    const f = await chain.fn(lin.latest, 'staked_sui_vault', 'request_unstake_atomic');
    if (!f) throw new Error('request_unstake_atomic not found');
    // The Safe / ReferralVault / Treasury struct packages are read from the function itself, then each object is the
    // only one of that type on chain.
    const p = f.parameters.map((x) => canon(x.repr));
    const safeType = p[1]?.replace(/^&/, '');
    const refType = p[2]?.replace(/^&/, '');
    const treType = p[3]?.replace(/^&mut /, '');
    const verified = await verifyFunction(chain, ledger, {
      pkg: lin.latest, module: 'staked_sui_vault', name: 'request_unstake_atomic', role: 'lst-redeem',
      params: [`&mut ${AF}::staked_sui_vault::StakedSuiVault`, `&${safeType}`, `&${refType}`, `&mut ${treType}`, `0x2::coin::Coin<${coinType}>`, TXC], returns: [`0x2::coin::Coin<${SUI}>`],
    });
    if (!/::safe::Safe<0x0*2::coin::TreasuryCap</.test(safeType) || !/::referral_vault::ReferralVault$/.test(refType) || !/::treasury::Treasury$/.test(treType)) throw new Error('unexpected request_unstake_atomic object types');
    const single = async (type, label) => {
      const rows = await chain.objectsByType(type, 5);
      if (rows.length !== 1) throw new Error(`${rows.length} ${label} objects`);
      return sharedOf(await chain.object(rows[0].objectId), type, label);
    };
    const vault = await single(vaultType, 'StakedSuiVault');
    const safe = await single(safeType, 'Safe<TreasuryCap<AFSUI>>');
    const ref = await single(refType, 'ReferralVault');
    const tre = await single(treType, 'Treasury');
    const paused = pausedFlags(vault.json);
    if (paused.length) throw new Error(`paused: ${paused.join(', ')}`);
    ledger.hint('aftermath', 'package', HINTS.aftermath.package, `package lineage ${AF}: latest v${lin.latestVersion} ${lin.latest}`);
    ledger.hint('aftermath', 'afsuiPackage', HINTS.aftermath.afsuiPackage, `coin package of ${coinType} in request_unstake_atomic's verified signature`);
    ledger.pkg({ address: lin.latest, role: 'aftermath-lst-latest', version: lin.latestVersion, original: AF, source: `${HINTS.aftermath.source}; packageVersions on chain` });
    lsts.push({
      protocol: 'aftermath', coinType, symbol: 'AFSUI', packageId: lin.latest,
      objects: [[vault.objectId, vault.type], [safe.objectId, safe.type], [ref.objectId, ref.type], [tre.objectId, tre.type]],
      mint: null, mintExcluded: 'staked_sui_vault::request_stake takes a validator address; choosing one is an owner decision',
      redeem: { inputType: coinType, outputType: SUI, calls: [{ target: verified, typeArgs: [], args: [objArg(vault.objectId, true), objArg(safe.objectId, false), objArg(ref.objectId, false), objArg(tre.objectId, true), '$coin'] }] },
      record: () => {
        for (const [o, role] of [[vault, 'aftermath-staked-sui-vault'], [safe, 'aftermath-afsui-safe'], [ref, 'aftermath-referral-vault'], [tre, 'aftermath-treasury']]) {
          ledger.obj(o.objectId, { role, type: o.type, source: `the only object of this type on chain (type taken from request_unstake_atomic's verified signature); ${HINTS.aftermath.source}`, checks: ['shared', `initialSharedVersion=${o.owner.initialSharedVersion}`, `type=${o.type}`] });
        }
      },
    });
  } catch (err) {
    ledger.exclude({ kind: 'lst-protocol', protocol: 'aftermath', reason: err.message });
  }
  return lsts;
}

// -----------------------------------------------------------------------------------------------------------------
// Route assembly
// -----------------------------------------------------------------------------------------------------------------

/** Cetus swap of the whole input coin through `pool` (flash_swap + repay with the input, leftover zero destroyed). */
export function cetusSwapStage({ cetus, poolId, coinA, coinB, inputType }) {
  const aToB = sameType(inputType, coinA);
  if (!aToB && !sameType(inputType, coinB)) throw new Error('swap input is not a pool coin');
  const [inT, outT] = aToB ? [coinA, coinB] : [coinB, coinA];
  const cfg = objArg(cetus.config.objectId, false);
  const pool = objArg(poolId, true);
  return {
    inputType: inT,
    outputType: outT,
    calls: [
      { target: '0x2::coin::value', typeArgs: [inT], args: ['$coin'] },
      { target: cetus.flashSwap, typeArgs: [coinA, coinB], args: [cfg, pool, { pure: 'bool', value: aToB }, { pure: 'bool', value: true }, { call: 0 }, { pure: 'u128', value: aToB ? CETUS_MIN_SQRT_PRICE : CETUS_MAX_SQRT_PRICE }, objArg(CLOCK, false)] },
      { target: '0x2::coin::into_balance', typeArgs: [inT], args: ['$coin'] },
      { target: '0x2::balance::zero', typeArgs: [outT], args: [] },
      { target: cetus.repaySwap, typeArgs: [coinA, coinB], args: [cfg, pool, aToB ? { call: 2 } : { call: 3 }, aToB ? { call: 3 } : { call: 2 }, { call: 1, index: 2 }] },
      { target: '0x2::balance::destroy_zero', typeArgs: [inT], args: [{ call: 1, index: aToB ? 0 : 1 }] },
      { target: '0x2::coin::from_balance', typeArgs: [outT], args: [{ call: 1, index: aToB ? 1 : 0 }] },
    ],
    output: { call: 6 },
  };
}

function protocolLabel(lst) {
  return lst.protocol === 'spring_sui' ? `ss-${lst.symbol.toLowerCase()}` : lst.protocol;
}

export function assembleRoutes({ flash, cetus, lstPools, amounts = BORROW_AMOUNTS_MIST, minProfit = MIN_PROFIT_MIST, ledger = null }) {
  const routes = [];
  for (const { lst, pools } of lstPools) {
    for (const pool of pools) {
      for (const direction of ['discount', 'premium']) {
        const conversion = direction === 'discount' ? lst.redeem : lst.mint;
        if (!conversion) continue;
        const swap = cetusSwapStage({ cetus, poolId: pool.row.objectId, coinA: pool.coinA, coinB: pool.coinB, inputType: direction === 'discount' ? SUI : lst.coinType });
        const id = `lst-${protocolLabel(lst)}-cetus-${short(pool.row.objectId)}-${direction}`;
        const objectTypes = Object.fromEntries([
          [cetus.config.objectId, cetus.config.type], [pool.row.objectId, pool.row.type], [addr(CLOCK), '0x2::clock::Clock'],
          ...lst.objects, ...((direction === 'premium' ? lst.mint : lst.redeem).calls.some((c) => c.args.some((a) => a?.object === addr(SYSTEM_STATE))) ? [[addr(SYSTEM_STATE), '0x3::sui_system::SuiSystemState']] : []),
        ]);
        routes.push({
          id, kind: 'lst', protocol: lst.protocol, dex: 'cetus', direction, enabled: true,
          flash: { packageId: flash.packageId, poolId: flash.poolId, baseType: flash.baseType, quoteType: flash.quoteType, side: flash.side, amounts: [...amounts] },
          stages: { swap, conversion },
          minProfitUnits: minProfit,
          objectTypes,
        });
        if (ledger) {
          for (const objectId of [...Object.keys(objectTypes), flash.poolId]) ledger.use(objectId, id);
        }
      }
    }
  }
  return routes;
}

// -----------------------------------------------------------------------------------------------------------------
// Main
// -----------------------------------------------------------------------------------------------------------------

export function stableJson(value) {
  return `${JSON.stringify(value, (_, v) => (typeof v === 'bigint' ? v.toString() : v), 2)}\n`;
}

// W69 round 2 (P1-1): the security audit exempts a 0x + 64-hex value only by exact value, from the list below. To keep
// that list to ids the bot actually uses, provenance writes every other id in display form.
const HEX64_G = /0x[0-9a-f]{64}/gi;
// Sui framework / system addresses (0x1 std, 0x2 sui, 0x3 system, 0x5 SuiSystemState, 0x6 Clock) in full form stay full.
const SYSTEM_FULL_IDS = Object.freeze(['0x1', '0x2', '0x3', '0x5', '0x6'].map(normalizeSuiAddress));
/** Every full 0x + 64-hex id in a text, lowercased (sorted, unique). */
export function fullIdsIn(text) {
  return [...new Set((String(text).match(HEX64_G) ?? []).map((h) => h.toLowerCase()))].sort();
}
/** Display form of an id the bot does not use: `0x1a4850..74e94` (first 6 and last 5 hex digits); never a full id. */
export function displayId(id) {
  const hex = String(id).toLowerCase().slice(2);
  return `0x${hex.slice(0, 6)}..${hex.slice(-5)}`;
}
/** The ids a provenance file may carry in full: every id the registry or hints file holds, the lineage pins, and system ids. */
export function usedFullIds(registryJson, hints) {
  const pins = Object.values(SUI_REGISTRY_LINEAGE_ORIGINALS).map((id) => id.toLowerCase());
  return new Set([...fullIdsIn(stableJson(registryJson)), ...fullIdsIn(stableJson(hints)), ...pins, ...SYSTEM_FULL_IDS]);
}
/** Provenance with every id outside `used` in display form (strings only; idempotent). */
export function renderProvenanceIds(provenance, used) {
  const walk = (v) => {
    if (typeof v === 'string') return v.replace(HEX64_G, (h) => (used.has(h.toLowerCase()) ? h : displayId(h)));
    if (Array.isArray(v)) return v.map(walk);
    if (v && typeof v === 'object') return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, walk(x)]));
    return v;
  };
  return walk(provenance);
}
/**
 * The reviewed exact-value id list (`reviewed_public_ids.json`): per covered file, every full id it holds. The lineage
 * pins of the armed-start proof (sui_registry_onchain_proof.mjs) must be the provenance package originals exactly.
 */
export function buildReviewedPublicIds({ registryJson, hints, provenance }) {
  const used = usedFullIds(registryJson, hints);
  const rendered = renderProvenanceIds(provenance, used);
  const pins = Object.values(SUI_REGISTRY_LINEAGE_ORIGINALS).map((id) => id.toLowerCase()).sort();
  const originals = [...new Set(rendered.packages.map((p) => p.original.toLowerCase()))].sort();
  if (JSON.stringify(pins) !== JSON.stringify(originals)) throw new Error('lineage pins differ from the provenance package originals');
  return {
    provenance: rendered,
    list: {
      schema: REVIEWED_IDS_SCHEMA,
      generator: 'sui_mev_bot/targets/generate_sui_registry.mjs',
      files: {
        [REVIEWED_ID_PATHS.registry]: fullIdsIn(stableJson(registryJson)),
        [REVIEWED_ID_PATHS.provenance]: fullIdsIn(stableJson(rendered)),
        [REVIEWED_ID_PATHS.hints]: fullIdsIn(stableJson(hints)),
        [REVIEWED_ID_PATHS.lineagePins]: pins,
      },
    },
  };
}

/** Offline self-check of a generated registry against recorded rows: the bot's loader, producer, PTB builder, signer policy. */
export async function dryLoad(registryJson, rowsById, { treasury = `0x${'b'.repeat(64)}`, checkpoint = '1', checkpointMs = Date.now() } = {}) {
  const registry = validateSuiRouteRegistry(registryJson);
  const producer = createSuiLiveCandidateProducer({ registry, sizing: true });
  const rpc = { multiGetObjects: async (ids) => ids.map((id) => (rowsById[addr(id)] ? structuredClone(rowsById[addr(id)]) : null)) };
  const entries = await producer.produce({ rpc, checkpoint, checkpointMs });
  const ptbs = entries.map((entry) => {
    const ptb = buildDeepBookLstArbPtb({ ...entry.plan, treasury });
    const verdict = verifySignablePtb(encodePtb(ptb), { treasury, allowedPackages: registry.packages, lenderPairs: registry.lenderPairs });
    return { routeId: entry.routeId, commands: ptb.commands.length, signable: verdict.ok, problems: verdict.problems ?? [] };
  });
  return { registry, entries, describe: producer.describe(), ptbs };
}

// Key names the audit refuses anywhere in a reviewed-id file (KEY_NAME_RE and the key-variable names of
// apex/security_audit.py, case-insensitive here): public-id data never needs one.
const KEY_NAME_IN_DATA_RE = /private[_ -]?key|secret[_ -]?key|mnemonic|seed[_ -]?phrase|\bsecret\b|\bpk\b|suiprivkey|[A-Za-z0-9]_(?:KEY|TOKEN)\b|AUTH_UUID/i;
const HEX_RUN_G = /(0[xX])?[0-9a-fA-F]{64,}/g;

/**
 * Offline self-check of the reviewed-id files (W69 round 2, P1-1), the node-side twin of the audit's closed-file rules plus
 * the provenance cross-checks the audit cannot do: every 64+ hex run is a lowercase `0x` + 64-hex id (no `0X`, no bare
 * hex), no key name appears, each file's full ids are exactly its list entry, the list is what the generator rebuilds
 * from the committed files, provenance carries in full only ids the registry / hints / lineage pins use, every registry
 * id has a verified provenance row, every hint id has an on-chain check row, and every registry object has a recorded
 * chain row of its declared type. `texts` maps the REVIEWED_ID_PATHS keys to file text. Returns problem strings.
 */
export function reviewedIdFileProblems({ texts, listJson, fixtureRows }) {
  const problems = [];
  const files = listJson?.files ?? {};
  for (const [key, rel] of Object.entries(REVIEWED_ID_PATHS)) {
    const text = String(texts[key] ?? '');
    for (const m of text.matchAll(HEX_RUN_G)) {
      if (m[1] !== '0x' || m[0].length !== 66 || m[0] !== m[0].toLowerCase()) problems.push(`${rel}: hex run that is not a lowercase 0x + 64-hex id`);
    }
    if (KEY_NAME_IN_DATA_RE.test(text)) problems.push(`${rel}: names a key`);
    const listed = Array.isArray(files[rel]) ? files[rel] : [];
    if (JSON.stringify(fullIdsIn(text)) !== JSON.stringify([...listed].sort())) problems.push(`${rel}: full ids differ from its reviewed list`);
  }
  let registryJson;
  let provenance;
  let hints;
  try {
    registryJson = JSON.parse(texts.registry);
    provenance = JSON.parse(texts.provenance);
    hints = JSON.parse(texts.hints);
  } catch {
    return [...problems, 'a covered data file is not JSON'];
  }
  try {
    const rebuilt = buildReviewedPublicIds({ registryJson, hints, provenance });
    if (stableJson(rebuilt.list) !== stableJson(listJson)) problems.push('reviewed list is not what the generator rebuilds');
    if (stableJson(rebuilt.provenance) !== stableJson(provenance)) problems.push('provenance carries a full id the registry / hints / pins do not use');
  } catch (err) {
    problems.push(`rebuild failed: ${err.message}`);
  }
  const verified = new Set();
  for (const p of provenance.packages ?? []) for (const h of fullIdsIn(`${p.address} ${p.original}`)) verified.add(h);
  for (const o of provenance.objects ?? []) for (const h of fullIdsIn(`${o.address} ${o.type}`)) verified.add(h);
  for (const f of provenance.functions ?? []) for (const h of fullIdsIn(JSON.stringify([f.target, f.parameters, f.returns]))) verified.add(h);
  for (const h of fullIdsIn(texts.registry)) if (!verified.has(h)) problems.push(`registry id ${displayId(h)} has no verified provenance row`);
  const hintRows = new Map((provenance.hints ?? []).map((h) => [String(h.id).toLowerCase(), h]));
  for (const h of fullIdsIn(texts.hints)) if (!(String(hintRows.get(h)?.check ?? '').length > 10)) problems.push(`hint ${displayId(h)} has no on-chain check row`);
  let registry;
  try {
    registry = validateSuiRouteRegistry(registryJson);
  } catch {
    return [...problems, 'registry does not validate'];
  }
  for (const route of registry.routes) {
    for (const id of new Set([...route.objectRefs.keys(), ...route.objectTypes.keys()])) {
      const row = fixtureRows?.[id];
      if (!row || row.owner?.kind !== 'Shared') problems.push(`${route.id}: object ${displayId(id)} has no recorded shared chain row`);
      else if (route.objectTypes.has(id) && canon(row.type) !== canon(route.objectTypes.get(id))) problems.push(`${route.id}: object ${displayId(id)} type differs from the recorded row`);
    }
  }
  return problems;
}

function parseArgs(argv) {
  const out = { graphql: DEFAULT_GRAPHQL_URL, out: SCRIPT_DIR, fixture: null, minSuiReserve: DEFAULT_MIN_SUI_RESERVE, poolsPerLst: DEFAULT_POOLS_PER_LST };
  for (let i = 0; i < argv.length; i += 1) {
    const k = argv[i];
    const v = argv[i + 1];
    if (k === '--graphql') { out.graphql = v; i += 1; } else if (k === '--out') { out.out = path.resolve(v); i += 1; } else if (k === '--fixture') { out.fixture = path.resolve(v); i += 1; } else if (k === '--min-sui-reserve') { out.minSuiReserve = BigInt(v); i += 1; } else if (k === '--pools-per-lst') { out.poolsPerLst = Number(v); i += 1; } else throw new Error(`unknown flag ${k}`);
  }
  if (!/^https:\/\//.test(out.graphql)) throw new Error('--graphql must be https');
  return out;
}

export async function generate({ graphql = DEFAULT_GRAPHQL_URL, minSuiReserve = DEFAULT_MIN_SUI_RESERVE, poolsPerLst = DEFAULT_POOLS_PER_LST, fetchImpl = globalThis.fetch, log = () => {} } = {}) {
  const reader = createGraphqlReader({ url: graphql, fetchImpl });
  const head = await reader.gql('{ chainIdentifier checkpoint { sequenceNumber timestamp } }');
  if (head.chainIdentifier !== MAINNET_CHAIN_ID) throw new Error(`not Sui mainnet: ${head.chainIdentifier}`);
  const checkpoint = String(head.checkpoint.sequenceNumber);
  const verifiedOn = head.checkpoint.timestamp.slice(0, 10);
  const chain = createChainReader(reader);
  const ledger = createLedger(checkpoint, verifiedOn);
  log(`checkpoint ${checkpoint}`);

  await systemAndClock(chain, ledger);
  const deepbook = await discoverDeepBook(chain, ledger);
  const primary = deepbook.lenders[0];
  if (!primary) throw new Error(`no verified DeepBook pool lends SUI: ${JSON.stringify(ledger.excluded)}`);
  const maxAmount = BORROW_AMOUNTS_MIST.reduce((m, a) => (BigInt(a) > m ? BigInt(a) : m), 0n);
  if (primary.vaultSui < maxAmount) throw new Error(`primary DeepBook vault ${primary.vaultSui} < largest borrow ${maxAmount}`);
  log(`deepbook: ${deepbook.lenders.length} SUI pools verified; primary ${primary.poolId}`);
  const cetus = await discoverCetus(chain, ledger);
  const lsts = await discoverLsts(chain, ledger);
  log(`lsts with a verified conversion: ${lsts.length}`);

  const lstPools = [];
  const venueCounts = { cetus: { discovered: 0, passedChecks: 0, included: 0 } };
  for (const lst of lsts) {
    const { discovered, kept } = await cetusPoolsFor(chain, ledger, cetus, lst, { minSuiReserve, keep: poolsPerLst });
    venueCounts.cetus.discovered += discovered;
    if (!kept.length) {
      if (lst.protocol !== 'spring_sui' || discovered > 0) ledger.exclude({ kind: 'lst', protocol: lst.protocol, coinType: lst.coinType, reason: `no Cetus ${lst.symbol}/SUI pool with >= ${minSuiReserve} SUI on its SUI side (${discovered} found)` });
      continue;
    }
    lst.record();
    if (!lst.mint && lst.mintExcluded) ledger.exclude({ kind: 'route-direction', protocol: lst.protocol, direction: 'premium', reason: lst.mintExcluded });
    lstPools.push({ lst, pools: kept });
    venueCounts.cetus.included += kept.length;
  }
  const cetusRows = ledger.excluded.filter((e) => e.kind === 'dex-pool' && e.venue === 'cetus');
  venueCounts.cetus.passedChecks = venueCounts.cetus.included + cetusRows.filter((e) => /not among/.test(e.reason)).length;
  venueCounts.cetus.excludedByReason = cetusRows.reduce((acc, e) => {
    const key = /SUI reserve .* < /.test(e.reason) ? 'SUI reserve below minimum' : e.reason.replace(/ \(.*$/, '');
    acc[key] = (acc[key] ?? 0) + 1;
    return acc;
  }, {});
  // Empty SpringSui-registry LSTs (zero supply) are counted, not listed one by one.
  const empty = ledger.excluded.filter((e) => e.kind === 'lst' && e.protocol === 'spring_sui' && /^empty LST/.test(e.reason));
  if (empty.length) {
    ledger.excluded.splice(0, ledger.excluded.length, ...ledger.excluded.filter((e) => !empty.includes(e)),
      { kind: 'lst', protocol: 'spring_sui', reason: 'empty LST (total_sui_supply or LST supply is 0) in the SpringSui registry', count: empty.length });
  }
  const springSilent = lsts.filter((l) => l.protocol === 'spring_sui').length - lstPools.filter((x) => x.lst.protocol === 'spring_sui').length;

  const flash = { packageId: deepbook.packageId, poolId: primary.poolId, baseType: primary.baseType, quoteType: primary.quoteType, side: primary.side };
  const routes = assembleRoutes({ flash, cetus, lstPools, ledger });
  if (!routes.length) throw new Error('no route verified');
  const registryJson = { schema: SUI_ROUTE_REGISTRY_SCHEMA, routes };
  const registry = validateSuiRouteRegistry(registryJson);
  const allowedPackages = [...registry.packages].sort();
  for (const pkg of allowedPackages) {
    if (!ledger.packages.has(pkg)) throw new Error(`registry package ${pkg} has no provenance row`);
  }

  // Record the exact rows the producer reads, then prove the registry offline with them.
  const producerIds = new Set();
  for (const route of registry.routes) {
    for (const id of route.objectRefs.keys()) producerIds.add(id);
    for (const id of route.objectTypes.keys()) producerIds.add(id);
  }
  const rows = await chain.objects([...producerIds]);
  const rowsById = Object.fromEntries([...rows].sort(([a], [b]) => (a < b ? -1 : 1)).map(([id, v]) => [id, v?.row ?? null]));
  const proof = await dryLoad(registryJson, rowsById, { checkpoint, checkpointMs: Date.parse(head.checkpoint.timestamp) });
  if (proof.entries.length !== routes.length * BORROW_AMOUNTS_MIST.length || proof.ptbs.some((p) => !p.signable)) {
    throw new Error(`dry load failed: ${proof.entries.length} candidates, skipped ${JSON.stringify(proof.describe.skipped)}, ptbs ${JSON.stringify(proof.ptbs.filter((p) => !p.signable))}`);
  }

  const fixture = { schema: 'apex.sui_mev_bot.route_registry_fixture.v1', chainIdentifier: head.chainIdentifier, checkpoint, checkpointTimestamp: head.checkpoint.timestamp, rows: rowsById };
  const usedObjects = [...ledger.objects.values()].filter((o) => (o.usedBy ?? []).length).sort((a, b) => (a.address < b.address ? -1 : 1));
  const otherLenders = deepbook.lenders.slice(1).map((l) => ({ object: l.poolId, side: l.side, vaultSuiMist: l.vaultSui.toString() }));
  const provenance = {
    schema: PROVENANCE_SCHEMA,
    bot: 'sui_mev_bot',
    envVar: 'SUI_MEV_REGISTRY_FILE',
    file: REGISTRY_FILE,
    regenerate: REGEN_COMMAND,
    chain: { chainIdentifier: head.chainIdentifier, checkpoint, checkpointTimestamp: head.checkpoint.timestamp, verifiedOn, graphql: new URL(graphql).host },
    params: { borrowAmountsMist: BORROW_AMOUNTS_MIST, minProfitUnitsMist: MIN_PROFIT_MIST, minSuiReserve: minSuiReserve.toString(), poolsPerLst, sizing: 'none (fixed amounts)' },
    counts: {
      routes: routes.length,
      candidatesPerTick: proof.entries.length,
      packages: allowedPackages.length,
      objects: usedObjects.length,
      functions: ledger.functions.size,
      excluded: ledger.excluded.length,
      springSuiLstsWithoutLiquidCetusPool: springSilent,
      byProtocol: Object.fromEntries(['spring_sui', 'alphafi', 'haedal', 'volo', 'aftermath'].map((p) => [p, routes.filter((r) => r.protocol === p).length])),
      venues: {
        cetus: venueCounts.cetus,
        ...Object.fromEntries(Object.entries(DEX_EXCLUSIONS).map(([v, reason]) => [v, { discovered: 'not searched', included: 0, reason }])),
      },
      flashLenders: { deepbookRegistryPools: deepbook.registryPoolCount, deepbookSuiPoolsVerified: deepbook.lenders.length, used: 1 },
    },
    allowedPackages,
    allowedPackagesEnvLine: `SUI_MEV_ALLOWED_PACKAGES=${allowedPackages.join(',')}`,
    flashLender: { primary: { object: primary.poolId, side: primary.side, vaultSuiMist: primary.vaultSui.toString(), poolInnerField: primary.innerField }, verifiedButUnused: otherLenders,
      unusedReason: 'routes carry no `sizing` model, so the producer borrows only from route.flash; NAVI / Scallop / other lenders enter only through sizing.lenders (owner ask 4)' },
    packages: [...ledger.packages.values()].filter((p) => allowedPackages.includes(p.address)).sort((a, b) => (a.address < b.address ? -1 : 1)),
    objects: usedObjects,
    functions: [...ledger.functions.values()].sort((a, b) => (a.target < b.target ? -1 : 1)),
    frameworkCalls: ['0x2::coin::value', '0x2::coin::into_balance', '0x2::coin::from_balance', '0x2::balance::zero', '0x2::balance::destroy_zero'],
    hints: ledger.hints,
    excluded: ledger.excluded,
    dryLoad: { candidates: proof.entries.length, signablePtbs: proof.ptbs.filter((p) => p.signable).length, commandsPerPtb: [...new Set(proof.ptbs.map((p) => p.commands))] },
    ownerAsks: [
      `Borrow sizes: every route uses fixed flash amounts ${BORROW_AMOUNTS_MIST.map((a) => `${BigInt(a) / 1_000_000_000n} SUI`).join(' / ')} (no sizing model, no maxBorrow). Raise only by owner decision.`,
      `Profit floor: minProfitUnits = ${MIN_PROFIT_MIST} MIST (0.05 SUI) per route, equal to the keeper's default SUI_MEV_MAX_GAS_BUDGET_MIST. SUI_MEV_MIN_NET_PROFIT_MIST stays at its default.`,
      'Trade vs watch: every route ships enabled so the DISARMED keeper scans and simulates it; arming (SUI_MEV_LIVE_ARMED=1) is the only switch that trades. Set "enabled": false on any route the owner wants watched only.',
      'Sizing ladder / extra lenders (NAVI, Scallop, a second DeepBook pool): not added. They need a per-route `sizing` model and lender borrow/repay encodings; owner to approve before any route borrows from more than one lender.',
      'Haedal and Aftermath premium routes (mint then sell) need a validator address for request_stake_coin / request_stake; owner to choose one (or leave discount-only).',
      'Gates: routes carry no pre-simulation price gate, so every tick simulates routes x amounts candidates. A redemption-rate vs sqrt_price^2 gate would cut that load; its fee margins are an owner call.',
      'Not yet simulated: this run made read-only calls only. The first disarmed scan with a funded operator (SUI_MEV_OPERATOR >= SUI_MEV_MIN_OPERATOR_MIST) is the first simulation of these PTBs; expect most candidates to fail the 0.05 SUI floor in a calm market.',
    ],
  };
  return { registryJson, provenance, fixture, proof, stats: reader.stats() };
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const { registryJson, provenance: rawProvenance, fixture, proof, stats } = await generate({ ...args, log: (m) => process.stderr.write(`${m}\n`) });
  const hints = JSON.parse(fs.readFileSync(path.join(SCRIPT_DIR, HINTS_FILE), 'utf8'));
  const { provenance, list } = buildReviewedPublicIds({ registryJson, hints, provenance: rawProvenance });
  fs.mkdirSync(args.out, { recursive: true });
  fs.writeFileSync(path.join(args.out, REGISTRY_FILE), stableJson(registryJson));
  fs.writeFileSync(path.join(args.out, PROVENANCE_FILE), stableJson(provenance));
  fs.writeFileSync(path.join(args.out, REVIEWED_IDS_FILE), stableJson(list));
  if (args.fixture) {
    fs.mkdirSync(path.dirname(args.fixture), { recursive: true });
    fs.writeFileSync(args.fixture, stableJson(fixture));
  }
  process.stdout.write(stableJson({ routes: provenance.counts.routes, candidates: proof.entries.length, counts: provenance.counts, allowedPackages: provenance.allowedPackages, requests: stats.requests }));
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  main().catch((err) => {
    process.stderr.write(`generate_sui_registry: ${err?.stack ?? err}\n`);
    process.exit(1);
  });
}
