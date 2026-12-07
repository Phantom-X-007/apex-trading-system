// W69 round 2 (lane-b): the armed-start proof for a route registry (SUI_MEV_REGISTRY_FILE).
//
// A registry file is data. Before the armed keeper loads its key, it must show that the registry admits nothing past the
// operator's SUI_MEV_ALLOWED_PACKAGES pin. Then, once, through the keeper's own chain-verified transport, it must show
// the chain agrees with the registry:
//
//   1. Pin (static, before any key or lock): every Move package of an ENABLED route, and every package of a registry
//      lender pair, is in SUI_MEV_ALLOWED_PACKAGES. The pin is required and is never widened by the registry.
//   2. Lineage (on chain): every pinned package and lender package is a version of one of the pinned originals below
//      (packageVersions). A package published by anyone else has its own lineage and is refused.
//   3. Objects (on chain, multiGetObjects): every object an enabled route references is Shared. Each one has the
//      Move type the registry declares in objectTypes, or, for a DeepBook flash pool, is
//      <original of the flash package>::pool::Pool<base, quote>. An object with no declared type is refused.
//
// Any failure refuses to arm: the CLI releases the signer lock and exits 2 before a signer exists, so 0 sends. The
// proof makes read-only calls only (one packageVersions page per package, one multiGetObjects page per 50 objects),
// all in parallel.

import { normalizeSuiAddress, parseTypeTag, sameTypeTag } from './sui_bcs_ptb.mjs';
import { MAX_OBJECTS_PER_QUERY } from './sui_rpc.mjs';

/**
 * The pinned original (v1) package of each lineage a registry route may call. The values were taken from
 * sui_mev_bot/targets/sui_route_registry.provenance.json (packages[].original, each read with packageVersions on Sui
 * mainnet by targets/generate_sui_registry.mjs). Adding a lineage is a reviewed code change. The registry cannot add one.
 */
export const SUI_REGISTRY_LINEAGE_ORIGINALS = Object.freeze({
  deepbook_v3: '0x2c8d603bc51326b8c13cef9dd07031a408a48dddb541963357661df5d3204809',
  cetus_clmm: '0x1eabed72c53feb3805120a081dc15963c204dc8d091542592abaf7a35689b2fb',
  haedal: '0xbde4ba4c2e274a60ce15c1cfff9e5c42e41654ac8b6d906a57efa4bd3c29f47d',
  volo: '0x549e8b69270defbfafd4f94e17ec44cdbdd99820b33bda2278dea3b9a32d3f55',
  aftermath_staked_sui_vault: '0x7f6ce7ade63857c4fd16ef7783fed2dfc4d7fb7e40615abdb653030b76aef0c6',
});

const FRAMEWORK = new Set(['0x1', '0x2', '0x3'].map(normalizeSuiAddress));
const short = (id) => `${id.slice(0, 10)}..`;

const lenderPackagesOf = (registry) => {
  const out = new Set();
  for (const pair of registry.lenderPairs ?? []) for (const target of pair) out.add(normalizeSuiAddress(String(target).split('::')[0]));
  return out;
};

/** Every package the registry needs admitted: its enabled routes' stage packages and every lender-pair package. */
export function registryRequiredPackages(registry) {
  return new Set([...registry.packages, ...lenderPackagesOf(registry)]);
}

/** Lender-pair packages that no stage calls: the signer admits them by exact borrow / repay target only, never whole. */
export function registryLenderOnlyPackages(registry) {
  return new Set([...lenderPackagesOf(registry)].filter((pkg) => !registry.packages.has(pkg)));
}

/** Packages the registry needs that the SUI_MEV_ALLOWED_PACKAGES pin does not hold (sorted; empty = within the pin). */
export function registryPackagesOutsidePin(registry, pin) {
  const pinned = new Set([...pin].map((pkg) => normalizeSuiAddress(String(pkg))));
  return [...registryRequiredPackages(registry)].filter((pkg) => !pinned.has(pkg)).sort();
}

/**
 * What each object of an enabled route must be on chain: { declared: Set<type>, pools: [{ packageId, baseType,
 * quoteType }] }. The flash pool (and a DeepBook sizing lender) is checked as a DeepBook pool of its lineage. Every
 * other object needs a declared type.
 */
export function registryObjectExpectations(registry) {
  const want = new Map();
  const at = (id) => {
    const key = normalizeSuiAddress(String(id));
    if (!want.has(key)) want.set(key, { declared: new Set(), pools: [] });
    return want.get(key);
  };
  for (const route of registry.routes) {
    if (!route.enabled) continue;
    const ids = new Set([...route.objectRefs.keys(), ...route.gateObjectIds, ...route.sizingObjectIds, ...route.objectTypes.keys()]);
    for (const lender of route.sizing?.lenders ?? []) {
      ids.add(lender.object);
      ids.add(lender.state);
      for (const id of lender.refs.keys()) ids.add(id);
      if (lender.encoding === 'deepbook_v3') at(lender.object).pools.push({ packageId: lender.packageId, baseType: lender.baseType, quoteType: lender.quoteType });
    }
    at(route.flash.poolId).pools.push({ packageId: route.flash.packageId, baseType: route.flash.baseType, quoteType: route.flash.quoteType });
    for (const id of ids) at(id);
    for (const [id, type] of route.objectTypes) at(id).declared.add(type);
  }
  return want;
}

function isLineagePool(typeRepr, original, baseType, quoteType) {
  try {
    const ast = parseTypeTag(typeRepr);
    return ast.kind === 'struct' && ast.address === original && ast.module === 'pool' && ast.name === 'Pool' &&
      ast.typeParams.length === 2 && sameTypeTag(ast.typeParams[0], baseType) && sameTypeTag(ast.typeParams[1], quoteType);
  } catch {
    return false;
  }
}

function sameLineage(a, b) {
  const va = Array.isArray(a?.versions) ? a.versions : null;
  const vb = Array.isArray(b?.versions) ? b.versions : null;
  if (!va || !vb || a.original !== b.original || va.length !== vb.length) return false;
  return va.every((v, i) => v.version === vb[i].version && v.address === vb[i].address);
}

/**
 * The on-chain half (steps 2 and 3) through `rpc` across >= 2 distinct GraphQL providers in parallel (`packageLineage`,
 * `multiGetObjects`). Returns { ok, problems: [{ code, id }], packages, objects, calls, ms }; never throws for chain
 * disagreement (a transport error is a PROOF_READ_FAILED problem).
 */
export async function proveSuiRegistryOnChain({ rpc, registry, pin, originals = SUI_REGISTRY_LINEAGE_ORIGINALS, now = () => performance.now() }) {
  const started = now();
  const problems = [];
  const seenProblems = new Set();
  const add = (code, id = null) => {
    const shortId = id ? short(id) : null;
    const key = `${code}|${shortId ?? ''}`;
    if (!seenProblems.has(key)) { seenProblems.add(key); problems.push({ code, id: shortId }); }
  };
  const allowedOriginals = new Set(Object.values(originals).map((id) => normalizeSuiAddress(String(id))));
  const packages = [...new Set([...[...pin].map((pkg) => normalizeSuiAddress(String(pkg))), ...registryRequiredPackages(registry)])].sort();
  const expectations = registryObjectExpectations(registry);
  const objectIds = [...expectations.keys()].sort();
  let calls = 0;
  const finish = () => Object.freeze({ ok: problems.length === 0, problems: Object.freeze(problems), packages: packages.length, objects: objectIds.length, calls, ms: Math.max(0, now() - started) });
  if (typeof rpc?.graphqlProviderClients !== 'function' && !Array.isArray(rpc?.providers) &&
      (typeof rpc?.packageLineage !== 'function' || typeof rpc?.multiGetObjects !== 'function')) {
    add('PROOF_READ_UNAVAILABLE');
    return finish();
  }
  let rawProviders;
  try {
    rawProviders = typeof rpc.graphqlProviderClients === 'function'
      ? await rpc.graphqlProviderClients()
      : (Array.isArray(rpc.providers) ? rpc.providers : [rpc]);
  } catch {
    add('PROOF_READ_FAILED');
    return finish();
  }
  const providers = [];
  const seenKeys = new Set();
  for (const p of rawProviders) {
    if (typeof p?.packageLineage !== 'function' || typeof p?.multiGetObjects !== 'function') { add('PROOF_READ_UNAVAILABLE'); return finish(); }
    if (p.providerKey && seenKeys.has(String(p.providerKey))) continue;
    if (p.providerKey) seenKeys.add(String(p.providerKey));
    providers.push(p);
  }
  if (providers.length === 0) { add('PROOF_NEEDS_TWO_PROVIDERS'); return finish(); }
  const pages = [];
  for (let i = 0; i < objectIds.length; i += MAX_OBJECTS_PER_QUERY) pages.push(objectIds.slice(i, i + MAX_OBJECTS_PER_QUERY));
  calls = providers.length * (packages.length + pages.length);
  const settled = await Promise.allSettled(providers.map(async (p) => {
    const [lineages, rows] = await Promise.all([
      Promise.all(packages.map((pkg) => p.packageLineage(pkg))),
      Promise.all(pages.map((ids) => p.multiGetObjects(ids))).then((chunks) => chunks.flat()),
    ]);
    if (!Array.isArray(rows) || rows.length !== objectIds.length) throw new Error('short rows');
    return { lineages, rows };
  }));
  const results = settled.filter((s) => s.status === 'fulfilled').map((s) => s.value);
  if (results.length === 0) { add('PROOF_READ_FAILED'); return finish(); }

  // Step A: structural / readability checks across every answering provider.
  const hasPkg = (lineage, pkg) => Array.isArray(lineage?.versions) && lineage.versions.some((v) => v.address === pkg);
  packages.forEach((pkg, i) => {
    if (FRAMEWORK.has(pkg)) return add('FRAMEWORK_PACKAGE_PINNED', pkg);
    for (const res of results) if (!hasPkg(res.lineages[i], pkg)) add('PACKAGE_LINEAGE_UNREADABLE', pkg);
    return undefined;
  });
  objectIds.forEach((id, i) => {
    const want = expectations.get(id);
    for (const res of results) {
      const row = res.rows[i];
      if (!row || row.objectId !== id) add('OBJECT_NOT_FOUND', id);
      else if (row.owner?.kind !== 'Shared') add('OBJECT_NOT_SHARED', id);
      else if (typeof row.type !== 'string') add('OBJECT_TYPE_UNREADABLE', id);
      else if (!want.declared.size && !want.pools.length) add('OBJECT_TYPE_UNDECLARED', id);
    }
  });
  // Step B: pinned lineage original checks across every answering provider.
  const originalOf = new Map();
  packages.forEach((pkg, i) => {
    if (FRAMEWORK.has(pkg)) return;
    for (const res of results) {
      const lineage = res.lineages[i];
      if (hasPkg(lineage, pkg) && !allowedOriginals.has(lineage.original)) add('PACKAGE_LINEAGE_NOT_PINNED', pkg);
      else if (hasPkg(lineage, pkg) && !originalOf.has(pkg)) originalOf.set(pkg, lineage.original);
    }
  });
  // Step C: cross-provider agreement across all answering providers.
  if (results.length >= 2) {
    const base = results[0];
    packages.forEach((pkg, i) => {
      if (FRAMEWORK.has(pkg)) return;
      for (const res of results.slice(1)) if (!sameLineage(base.lineages[i], res.lineages[i])) { add('PROOF_PROVIDER_DISAGREEMENT', pkg); originalOf.delete(pkg); }
    });
    const typedShared = (row, id) => Boolean(row && row.objectId === id && row.owner?.kind === 'Shared' && typeof row.type === 'string');
    objectIds.forEach((id, i) => {
      const row0 = base.rows[i];
      if (!typedShared(row0, id)) return;
      for (const res of results.slice(1)) {
        const rowK = res.rows[i];
        if (typedShared(rowK, id) && (row0.owner.initialSharedVersion !== rowK.owner.initialSharedVersion || !sameTypeTag(row0.type, rowK.type))) add('PROOF_PROVIDER_DISAGREEMENT', id);
      }
    });
  }
  // Step D: declared object types and DeepBook flash-pool lineage across every answering provider.
  objectIds.forEach((id, i) => {
    const want = expectations.get(id);
    for (const res of results) {
      const row = res.rows[i];
      if (!row || row.objectId !== id || row.owner?.kind !== 'Shared' || typeof row.type !== 'string') continue;
      for (const type of want.declared) if (!sameTypeTag(row.type, type)) add('OBJECT_TYPE_MISMATCH', id);
      for (const pool of want.pools) {
        const original = originalOf.get(pool.packageId);
        if (!original || !isLineagePool(row.type, original, pool.baseType, pool.quoteType)) add('FLASH_POOL_NOT_OF_LINEAGE', id);
      }
    }
  });
  // Step E: require >= 2 distinct answering providers.
  if (results.length < 2) add('PROOF_NEEDS_TWO_PROVIDERS');
  return finish();
}
