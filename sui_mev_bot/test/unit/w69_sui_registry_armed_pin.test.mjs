// W69 round 2 (lane-b, P1-2): a tampered registry can no longer self-authorise Move packages into the armed signer.
//   - SUI_MEV_ALLOWED_PACKAGES is a required PIN, never unioned with the registry: an enabled route or lender pair
//     outside it refuses arming (REGISTRY_PACKAGE_NOT_ALLOWLISTED);
//   - packages and lender pairs come from ENABLED routes only (Gemini's disabled-route repro);
//   - the registry is loaded and strictly validated (unknown keys refused at every level) BEFORE the key and the lock;
//   - at armed start, one on-chain proof through the keeper's transport: pinned lineage + shared objects of declared type.
// Fully offline: fetch is trapped; the chain is a stub built from the recorded mainnet rows and the provenance file.
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { buildDeepBookLstArbPtb, encodePtb } from '../../ptb_builder.mjs';
import { enforceLiveArmingPreflight, verifySignablePtb } from '../../ptb_signer_seam.mjs';
import { normalizeSuiAddress } from '../../sui_bcs_ptb.mjs';
import { createSuiEd25519Keypair, encodeSuiPrivateKey } from '../../sui_ed25519_signer.mjs';
import { runCli } from '../../sui_keeper.mjs';
import { validateSuiRouteRegistry } from '../../sui_live_candidate_producer.mjs';
import {
  SUI_REGISTRY_LINEAGE_ORIGINALS, proveSuiRegistryOnChain, registryPackagesOutsidePin,
} from '../../sui_registry_onchain_proof.mjs';
import { suiSignerLockPath } from '../../ptb_signer_seam.mjs';
import { dryLoad } from '../../targets/generate_sui_registry.mjs';

globalThis.fetch = () => { throw new Error('network trap: this test is offline'); };

const HERE = dirname(fileURLToPath(import.meta.url));
const BOT = resolve(HERE, '..', '..');
const raw = JSON.parse(readFileSync(join(BOT, 'targets', 'sui_route_registry.json'), 'utf8'));
const provenance = JSON.parse(readFileSync(join(BOT, 'targets', 'sui_route_registry.provenance.json'), 'utf8'));
const fixture = JSON.parse(readFileSync(join(BOT, 'test', 'fixtures', 'sui_route_registry.objects.json'), 'utf8'));
const PIN = provenance.allowedPackagesEnvLine.split('=')[1];
const PIN_SET = new Set(PIN.split(','));
const EVIL = normalizeSuiAddress(`0x${'fa'.repeat(32)}`);
const TREASURY = normalizeSuiAddress(`0x${'b7'.repeat(32)}`);
const SEED = () => Buffer.alloc(32, 0x5a); // fresh each use: the keypair wipes its seed
const OPERATOR = createSuiEd25519Keypair(SEED()).address;

const evilRoute = ({ enabled }) => {
  const route = structuredClone(raw.routes[0]);
  route.id = 'evil-drain';
  route.enabled = enabled;
  route.stages.swap.calls[1].target = `${EVIL}::drain::hook`;
  return route;
};
const withRoute = (route) => ({ ...structuredClone(raw), routes: [...structuredClone(raw.routes), route] });

/** Chain stub from the recorded rows + provenance lineages; `lineage` / `rows` override per package / object. */
function chainStub({ lineage = {}, rows = {} } = {}) {
  const calls = { packageLineage: 0, multiGetObjects: 0, executeTransaction: 0 };
  const lineages = Object.fromEntries(provenance.packages.map((p) => [p.address, {
    original: p.original,
    versions: [...new Set([p.original, p.address])].map((address, i) => ({ address, version: i + 1 })),
  }]));
  const packageLineage = async (pkg) => {
    calls.packageLineage += 1;
    const id = normalizeSuiAddress(pkg);
    const l = lineage[id] ?? lineages[id] ?? { original: id, versions: [{ address: id, version: 1 }] };
    return structuredClone(l);
  };
  const multiGetObjects = async (ids) => {
    calls.multiGetObjects += 1;
    return ids.map((id) => {
      const key = normalizeSuiAddress(id);
      const row = Object.hasOwn(rows, key) ? rows[key] : fixture.rows[key];
      return row ? structuredClone(row) : null;
    });
  };
  const provider = (providerKey) => ({ providerKey, packageLineage, multiGetObjects });
  return {
    calls,
    providers: [provider('stub-a.test'), provider('stub-b.test')],
    packageLineage,
    multiGetObjects,
    executeTransaction: async () => { calls.executeTransaction += 1; throw new Error('never'); },
  };
}

function cli(t, { registry = raw, pin = PIN, inlineKey = true, extraEnv = {} } = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'w69-sui-pin-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const registryFile = join(dir, 'routes.json');
  writeFileSync(registryFile, typeof registry === 'string' ? registry : JSON.stringify(registry));
  const env = {
    SUI_MEV_LIVE_ARMED: '1',
    ...(inlineKey ? { APEX_SUI_PRIVATE_KEY: encodeSuiPrivateKey(SEED()) } : { APEX_SUI_PRIVATE_KEY_FILE: join(dir, 'missing.key') }),
    SUI_MEV_OPERATOR: OPERATOR,
    SUI_MEV_TREASURY: TREASURY,
    APEX_SUI_RPC_URLS: 'https://sui-gql-a.test/graphql,https://sui-gql-b.test/graphql',
    SUI_MEV_STATE_DIR: join(dir, 'state'),
    SUI_MEV_SIGNER_LOCK_DIR: join(dir, 'locks'),
    SUI_MEV_REGISTRY_FILE: registryFile,
    SUI_MEV_ALLOWED_PACKAGES: pin,
    ...extraEnv,
  };
  return {
    dir,
    env,
    lockFile: suiSignerLockPath(OPERATOR, env.SUI_MEV_SIGNER_LOCK_DIR),
    async run(rpc = chainStub(), deps = {}) {
      const err = [];
      const out = [];
      const code = await runCli(['--once'], { env, rpc, stdout: (l) => out.push(l), stderr: (l) => err.push(l), ...deps });
      return { code, stderr: err.join(''), stdout: out.join(''), rpc };
    },
  };
}

test('Gemini repro: a disabled route adds no package or lender pair, so its PTB is refused by the signer policy', async () => {
  const registry = validateSuiRouteRegistry(withRoute(evilRoute({ enabled: false })));
  assert.equal(registry.packages.has(EVIL), false, 'disabled route package is not allowlisted');
  assert.deepEqual([...registry.packages].sort(), provenance.allowedPackages);
  assert.ok(registry.lenderPairs.every((pair) => pair.every((target) => !target.startsWith(EVIL))));
  assert.deepEqual(registryPackagesOutsidePin(registry, PIN_SET), []);
  // A PTB that calls the evil hook (built as if the disabled route had been produced) is not signable.
  const { entries } = await dryLoad(raw, fixture.rows, { treasury: TREASURY, checkpoint: fixture.checkpoint });
  const plan = structuredClone(entries[0].plan);
  plan.swap.calls[1].target = `${EVIL}::drain::hook`;
  const verdict = verifySignablePtb(encodePtb(buildDeepBookLstArbPtb({ ...plan, treasury: TREASURY })), {
    treasury: TREASURY, allowedPackages: registry.packages, lenderPairs: registry.lenderPairs,
  });
  assert.equal(verdict.ok, false);
  // Enabled, the same route needs a package outside the pin.
  assert.deepEqual(registryPackagesOutsidePin(validateSuiRouteRegistry(withRoute(evilRoute({ enabled: true }))), PIN_SET), [EVIL]);
});

test('armed: the pin is required with a registry, and an enabled route outside it refuses before the key or lock', async (t) => {
  assert.throws(() => enforceLiveArmingPreflight(cli(t, { pin: '' }).env), /PACKAGE_ALLOWLIST_REQUIRED/);
  const empty = await cli(t, { pin: '' }).run();
  assert.equal(empty.code, 2);
  assert.match(empty.stderr, /PACKAGE_ALLOWLIST_REQUIRED/);
  // The key file does not exist: reaching the key would print SUI_KEY..., so this refusal comes before it.
  const fx = cli(t, { registry: withRoute(evilRoute({ enabled: true })), inlineKey: false });
  const res = await fx.run();
  assert.equal(res.code, 2);
  assert.match(res.stderr, /REGISTRY_PACKAGE_NOT_ALLOWLISTED/);
  assert.equal(existsSync(join(fx.dir, 'locks')), false, 'the signer lock was never taken');
  assert.deepEqual(res.rpc.calls, { packageLineage: 0, multiGetObjects: 0, executeTransaction: 0 });
  // The same pin with the route disabled gets past the registry gate to the key.
  const disabled = await cli(t, { registry: withRoute(evilRoute({ enabled: false })), inlineKey: false }).run();
  assert.equal(disabled.code, 2);
  assert.doesNotMatch(disabled.stderr, /REGISTRY_PACKAGE_NOT_ALLOWLISTED/);
});

const UNKNOWN_KEY_CASES = {
  top: (d) => { d.HL_MAINNET_AGENT_KEY = '1'; },
  route: (d) => { d.routes[0].extra = 1; },
  flash: (d) => { d.routes[0].flash.extra = 1; },
  stages: (d) => { d.routes[0].stages.extra = {}; },
  stage: (d) => { d.routes[0].stages.swap.extra = 1; },
  call: (d) => { d.routes[0].stages.swap.calls[1].extra = 1; },
  objectArg: (d) => { d.routes[0].stages.swap.calls[1].args[0].extra = 1; },
  pureArg: (d) => { d.routes[0].stages.swap.calls[1].args[2].extra = 1; },
  callArg: (d) => { d.routes[0].stages.swap.calls[1].args[4].extra = 1; },
  valuation: (d) => { d.routes[0].valuation = { numerator: '1', denominator: '1', extra: 1 }; },
  gate: (d) => { d.routes[0].gates = [{ left: { value: '1' }, op: 'gt', right: { value: '0' }, extra: 1 }]; },
  gateField: (d) => { d.routes[0].gates = [{ left: { value: '1', extra: 1 }, op: 'gt', right: { value: '0' } }]; },
  sizing: (d) => {
    const leg = { kind: 'linear', rateNum: { value: '1' }, rateDen: { value: '1' } };
    d.routes[0].sizing = { legs: [leg, leg], extra: 1 };
  },
  sizingLeg: (d) => {
    const leg = { kind: 'linear', rateNum: { value: '1' }, rateDen: { value: '1' } };
    d.routes[0].sizing = { legs: [leg, { ...leg, extra: 1 }] };
  },
};

test('the registry rejects unknown keys at every level, and the armed CLI refuses one before the key and lock', async (t) => {
  for (const [level, mutate] of Object.entries(UNKNOWN_KEY_CASES)) {
    const doc = structuredClone(raw);
    mutate(doc);
    assert.throws(() => validateSuiRouteRegistry(doc), (err) => err.code === 'INVALID_REGISTRY' && /unknown key/.test(err.message)
      && !err.message.includes('HL_MAINNET_AGENT_KEY') && !err.message.includes('extra'), level);
  }
  const doc = structuredClone(raw);
  UNKNOWN_KEY_CASES.top(doc);
  const fx = cli(t, { registry: doc, inlineKey: false });
  const res = await fx.run();
  assert.equal(res.code, 2);
  assert.match(res.stderr, /INVALID_REGISTRY/);
  assert.doesNotMatch(res.stderr, /SUI_KEY|key/i, 'refused before the key is read');
  assert.equal(existsSync(join(fx.dir, 'locks')), false);
  const unreadable = cli(t, { inlineKey: false });
  rmSync(unreadable.env.SUI_MEV_REGISTRY_FILE);
  const gone = await unreadable.run();
  assert.equal(gone.code, 2);
  assert.match(gone.stderr, /REGISTRY_UNREADABLE/);
});

test('on-chain proof: the committed registry passes against the recorded rows in one parallel round (5 + 1 reads)', async () => {
  const registry = validateSuiRouteRegistry(raw);
  const rpc = chainStub();
  const proof = await proveSuiRegistryOnChain({ rpc, registry, pin: PIN_SET });
  assert.equal(proof.ok, true, JSON.stringify(proof.problems));
  assert.equal(proof.packages, 5);
  assert.equal(proof.objects, Object.keys(fixture.rows).length);
  assert.equal(proof.calls, 12);
  assert.deepEqual(rpc.calls, { packageLineage: 10, multiGetObjects: 2, executeTransaction: 0 });
  assert.deepEqual(new Set(provenance.packages.map((p) => p.original)), new Set(Object.values(SUI_REGISTRY_LINEAGE_ORIGINALS)));
});

test('on-chain proof refuses a fake lineage, a non-shared or retyped object, a foreign flash pool and an undeclared object', async () => {
  const registry = validateSuiRouteRegistry(raw);
  const deepbook = provenance.packages.find((p) => p.original === SUI_REGISTRY_LINEAGE_ORIGINALS.deepbook_v3).address;
  const cases = [];
  // A lookalike package published by someone else is its own original.
  cases.push(['PACKAGE_LINEAGE_NOT_PINNED', { lineage: { [deepbook]: { original: deepbook, versions: [{ address: deepbook, version: 1 }] } } }]);
  // A lineage reply that does not contain the package.
  cases.push(['PACKAGE_LINEAGE_UNREADABLE', { lineage: { [deepbook]: { original: SUI_REGISTRY_LINEAGE_ORIGINALS.deepbook_v3, versions: [{ address: SUI_REGISTRY_LINEAGE_ORIGINALS.deepbook_v3, version: 1 }] } } }]);
  const route = registry.routes[0];
  const typed = [...route.objectTypes.keys()].find((id) => /::pool::Pool</.test(route.objectTypes.get(id)));
  cases.push(['OBJECT_NOT_SHARED', { rows: { [typed]: { ...fixture.rows[typed], owner: { kind: 'AddressOwner', address: OPERATOR } } } }]);
  cases.push(['OBJECT_TYPE_MISMATCH', { rows: { [typed]: { ...fixture.rows[typed], type: fixture.rows[typed].type.replace('::pool::Pool<', '::pool::PoolX<') } } }]);
  cases.push(['OBJECT_NOT_FOUND', { rows: { [typed]: null } }]);
  const flash = route.flash.poolId;
  cases.push(['FLASH_POOL_NOT_OF_LINEAGE', { rows: { [flash]: { ...fixture.rows[flash], type: fixture.rows[flash].type.replace(SUI_REGISTRY_LINEAGE_ORIGINALS.deepbook_v3, EVIL) } } }]);
  for (const [code, opts] of cases) {
    const proof = await proveSuiRegistryOnChain({ rpc: chainStub(opts), registry, pin: PIN_SET });
    assert.equal(proof.ok, false, code);
    assert.ok(proof.problems.some((p) => p.code === code), `${code}: ${JSON.stringify(proof.problems)}`);
  }
  const undeclared = structuredClone(raw);
  delete undeclared.routes[0].objectTypes[typed];
  const proof = await proveSuiRegistryOnChain({ rpc: chainStub(), registry: validateSuiRouteRegistry(undeclared), pin: PIN_SET });
  assert.ok(proof.problems.some((p) => p.code === 'OBJECT_TYPE_UNDECLARED'), JSON.stringify(proof.problems));
  const noRead = await proveSuiRegistryOnChain({ rpc: { multiGetObjects: async () => [] }, registry, pin: PIN_SET });
  assert.deepEqual(noRead.problems.map((p) => p.code), ['PROOF_READ_UNAVAILABLE']);
});

test('armed CLI: a fake package lineage is refused at start after the lock, which is released; 0 sends', async (t) => {
  const deepbook = provenance.packages.find((p) => p.original === SUI_REGISTRY_LINEAGE_ORIGINALS.deepbook_v3).address;
  const fx = cli(t);
  const proofs = [];
  const res = await fx.run(chainStub({ lineage: { [deepbook]: { original: deepbook, versions: [{ address: deepbook, version: 1 }] } } }), {
    onRegistryProof: (p) => proofs.push(p),
  });
  assert.equal(res.code, 2);
  assert.match(res.stderr, /REGISTRY_ONCHAIN_PROOF_FAILED \(PACKAGE_LINEAGE_NOT_PINNED/);
  assert.equal(proofs.length, 1);
  assert.equal(res.rpc.calls.executeTransaction, 0, '0 sends');
  assert.equal(res.rpc.calls.packageLineage, 10, 'the proof ran after the key and lock, across 2 distinct providers');
  assert.equal(existsSync(fx.lockFile), false, 'the lock taken before the proof is released');
  assert.equal(res.stdout, '', 'no keeper tick ran');
});
