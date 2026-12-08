// W69 (lane-b): the committed, on-chain-verified route registry (sui_mev_bot/targets/) loads through the bot's own
// loader, every package / object / Move call in it has a provenance row, env.example points at it, and a dry load from
// the recorded mainnet object rows yields one candidate per route x amount whose PTB the live signer policy accepts.
// Fully offline: fetch is trapped for the whole file.
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { buildDeepBookLstArbPtb, encodePtb } from '../../ptb_builder.mjs';
import {
  FRAMEWORK_CALL_ALLOWLIST, enforceLiveArmingPreflight, parseAllowedPackages, verifySignablePtb,
} from '../../ptb_signer_seam.mjs';
import { normalizeSuiAddress, sameTypeTag } from '../../sui_bcs_ptb.mjs';
import { createSuiKeeper, loadSuiConfig } from '../../sui_keeper.mjs';
import { createSuiLiveCandidateProducer, loadSuiRouteRegistry, validateSuiRouteRegistry } from '../../sui_live_candidate_producer.mjs';
import { createSuiSampleFixture } from '../../sui_sample_fixture.mjs';
import {
  BORROW_AMOUNTS_MIST, MIN_PROFIT_MIST, REVIEWED_ID_PATHS, assertGeneratorReadOnly, buildReviewedPublicIds, cetusSwapStage, dryLoad,
  reviewedIdFileProblems,
} from '../../targets/generate_sui_registry.mjs';

globalThis.fetch = () => { throw new Error('network trap: this test is offline'); };

const HERE = dirname(fileURLToPath(import.meta.url));
const BOT = resolve(HERE, '..', '..');
const REPO = resolve(BOT, '..');
const REGISTRY_FILE = join(BOT, 'targets', 'sui_route_registry.json');
const raw = JSON.parse(readFileSync(REGISTRY_FILE, 'utf8'));
const provenance = JSON.parse(readFileSync(join(BOT, 'targets', 'sui_route_registry.provenance.json'), 'utf8'));
const fixture = JSON.parse(readFileSync(join(BOT, 'test', 'fixtures', 'sui_route_registry.objects.json'), 'utf8'));
const TREASURY = normalizeSuiAddress(`0x${'b7'.repeat(32)}`);
const SUI = '0x2::sui::SUI';
const addr = (v) => normalizeSuiAddress(v);

function fixtureRpc(rows = fixture.rows) {
  return { multiGetObjects: async (ids) => ids.map((id) => (rows[addr(id)] ? structuredClone(rows[addr(id)]) : null)) };
}

test('the committed registry loads through the bot loader (file form) and stays within the conservative defaults', () => {
  const registry = loadSuiRouteRegistry({ file: REGISTRY_FILE });
  assert.equal(registry.routes.length, provenance.counts.routes);
  assert.ok(registry.routes.length >= 1);
  for (const route of registry.routes) {
    assert.equal(route.kind, 'lst');
    assert.equal(route.enabled, true, 'disarmed scan sees every route; arming is the trade switch');
    assert.equal(route.minProfitUnits, MIN_PROFIT_MIST);
    assert.equal(route.minProfitUnits, '50000000', 'floor = the keeper default gas budget');
    assert.deepEqual(route.flash.amounts, [...BORROW_AMOUNTS_MIST]);
    assert.deepEqual(route.flash.amounts, ['10000000000', '100000000000'], '10 / 100 SUI, nothing raised');
    assert.equal(route.flash.maxBorrow, null);
    assert.equal(route.sizing, null, 'no sizing model: no multi-lender borrowing without an owner decision');
    assert.ok(sameTypeTag(route.flash.side === 'base' ? route.flash.baseType : route.flash.quoteType, SUI), 'profit asset is SUI');
    assert.equal(route.valuation, null);
    assert.ok(route.objectTypes.size >= 3, 'every stage object declares its on-chain type');
  }
  // Every route id is unique and readable.
  assert.equal(new Set(registry.routes.map((r) => r.id)).size, registry.routes.length);
});

test('every package, object and Move call in the registry has a provenance row; the allowlist is exactly the registry set', () => {
  const registry = validateSuiRouteRegistry(raw);
  const pkgs = [...registry.packages].sort();
  assert.deepEqual(pkgs, provenance.allowedPackages);
  const pkgRows = new Map(provenance.packages.map((p) => [p.address, p]));
  for (const pkg of pkgs) {
    const row = pkgRows.get(pkg);
    assert.ok(row, `package ${pkg} has a provenance row`);
    assert.ok(row.source && row.checkpoint && row.verifiedOn && Number.isInteger(row.version), `package ${pkg} row is complete`);
  }
  const objRows = new Map(provenance.objects.map((o) => [o.address, o]));
  const fnRows = new Set(provenance.functions.map((f) => f.target));
  for (const route of registry.routes) {
    for (const id of new Set([...route.objectRefs.keys(), ...route.objectTypes.keys()])) {
      const row = objRows.get(id);
      assert.ok(row, `${route.id}: object ${id} has a provenance row`);
      assert.ok(row.usedBy.includes(route.id), `${route.id}: provenance lists it as a user of ${id}`);
      assert.ok(row.checks.includes('shared'), `${id} was verified shared`);
      if (route.objectTypes.has(id)) assert.ok(sameTypeTag(route.objectTypes.get(id), row.type), `${id} declared type = verified type`);
    }
    const stages = [route.plan.swap, route.plan.conversion];
    for (const call of stages.flatMap((s) => s.calls)) {
      if (FRAMEWORK_CALL_ALLOWLIST.has(call.target)) continue;
      assert.ok(fnRows.has(call.target), `${route.id}: ${call.target} has a verified function row`);
    }
    for (const side of ['base', 'quote']) {
      assert.ok(fnRows.has(`${route.flash.packageId}::pool::borrow_flashloan_${side}`), `flash borrow ${side} verified`);
      assert.ok(fnRows.has(`${route.flash.packageId}::pool::return_flashloan_${side}`), `flash return ${side} verified`);
    }
    assert.equal(provenance.flashLender.primary.object, route.flash.poolId);
    assert.ok(BigInt(provenance.flashLender.primary.vaultSuiMist) >= BigInt(route.flash.amounts.at(-1)), 'vault covers the largest borrow');
  }
  assert.deepEqual(provenance.counts.byProtocol, Object.fromEntries(['spring_sui', 'alphafi', 'haedal', 'volo', 'aftermath']
    .map((p) => [p, registry.routes.filter((r) => r.protocol === p).length])));
  assert.ok(provenance.ownerAsks.length >= 5);
});

test('env.example points SUI_MEV_REGISTRY_FILE at the committed file (shipped commented, as W58 pins) and stays disarmed', () => {
  const lines = readFileSync(join(BOT, 'env.example'), 'utf8').split(/\r?\n/);
  const env = Object.fromEntries(lines.filter((l) => /^[A-Z][A-Z0-9_]*=/.test(l)).map((l) => [l.slice(0, l.indexOf('=')), l.slice(l.indexOf('=') + 1)]));
  assert.equal(env.SUI_MEV_LIVE_ARMED, '0');
  // W58 pin (tests/test_wave58_sui_live_signer.py): the registry / allowlist / key lines ship commented out.
  for (const name of ['SUI_MEV_REGISTRY_FILE', 'SUI_MEV_ALLOWED_PACKAGES', 'APEX_SUI_PRIVATE_KEY', 'APEX_SUI_PRIVATE_KEY_FILE']) {
    assert.equal(env[name], undefined, `${name} is not active`);
  }
  const registryLine = lines.filter((l) => l.startsWith('#SUI_MEV_REGISTRY_FILE='));
  assert.deepEqual(registryLine, ['#SUI_MEV_REGISTRY_FILE=sui_mev_bot/targets/sui_route_registry.json']);
  const registryPath = registryLine[0].split('=')[1];
  assert.equal(resolve(REPO, registryPath), REGISTRY_FILE);
  assert.deepEqual(lines.filter((l) => l.startsWith('#SUI_MEV_ALLOWED_PACKAGES=')), ['#SUI_MEV_ALLOWED_PACKAGES=']);
  // W69 round 2: the pin is the operator's, never the registry's. env.example names where the exact verified line is.
  assert.ok(lines.some((l) => /provenance\.allowedPackagesEnvLine/.test(l)), 'env.example points at the verified pin line');
  assert.ok(!lines.some((l) => /allowlists exactly the registry|needs no\s*$|paste that line here only to pin/.test(l)), 'the round-1 union wording is gone');
  assert.deepEqual([...loadSuiRouteRegistry({ file: resolve(REPO, registryPath) }).packages].sort(), provenance.allowedPackages);
  assert.ok(provenance.allowedPackagesEnvLine.startsWith('SUI_MEV_ALLOWED_PACKAGES=0x'));
  assert.deepEqual([...parseAllowedPackages(provenance.allowedPackagesEnvLine.split('=')[1])].sort(), provenance.allowedPackages);
  const armed = {
    SUI_MEV_LIVE_ARMED: '1', APEX_SUI_PRIVATE_KEY_FILE: '/nonexistent/never-read', SUI_MEV_OPERATOR: `0x${'a'.repeat(64)}`,
    SUI_MEV_TREASURY: `0x${'c'.repeat(64)}`, SUI_MEV_REGISTRY_FILE: registryPath,
    APEX_SUI_RPC_URLS: 'https://sui-gql-a.test/graphql,https://sui-gql-b.test/graphql',
  };
  // A registry no longer stands in for the pin (static gates only; no key is loaded here).
  assert.throws(() => enforceLiveArmingPreflight({ ...armed, SUI_MEV_ALLOWED_PACKAGES: '' }), /PACKAGE_ALLOWLIST_REQUIRED/);
  assert.doesNotThrow(() => enforceLiveArmingPreflight({ ...armed, SUI_MEV_ALLOWED_PACKAGES: provenance.allowedPackagesEnvLine.split('=')[1] }));
});

// W69 round 2 (P1-1): apex/security_audit.py exempts a 0x + 64-hex value only by exact value, per file, from
// targets/reviewed_public_ids.json. This is its node-side twin plus the provenance / chain-row cross-checks.
const readText = (rel) => readFileSync(join(REPO, rel), 'utf8');
const committedTexts = () => Object.fromEntries(Object.entries(REVIEWED_ID_PATHS).map(([k, rel]) => [k, readText(rel)]));
const reviewedList = JSON.parse(readFileSync(join(BOT, 'targets', 'reviewed_public_ids.json'), 'utf8'));
const KEY_HEX = 'ab'.repeat(32); // synthetic key-shaped value

test('reviewed-id files: exact list, rebuilt by the generator, closed to unlisted hex and key names', () => {
  assert.deepEqual(reviewedIdFileProblems({ texts: committedTexts(), listJson: reviewedList, fixtureRows: fixture.rows }), []);
  const rebuilt = buildReviewedPublicIds({ registryJson: raw, hints: JSON.parse(committedTexts().hints), provenance });
  assert.deepEqual(rebuilt.list, reviewedList);
  const union = new Set(Object.values(reviewedList.files).flat());
  assert.ok(union.size <= 41, `${union.size} full ids (round 1 carried 153)`);
  // Excluded and unused ids are display form only.
  for (const e of provenance.excluded) if (e.object) assert.match(e.object, /^0x[0-9a-f]{6}\.\.[0-9a-f]{5}$/);
  for (const l of provenance.flashLender.verifiedButUnused) assert.match(l.object, /^0x[0-9a-f]{6}\.\.[0-9a-f]{5}$/);
  // The hex scan is case-insensitive and refuses 0X.
  for (const text of Object.values(committedTexts())) assert.doesNotMatch(text, /0X[0-9a-fA-F]/);
});

test('reviewed-id bypasses A / B / C (Gemini round 1) are each refused offline', () => {
  const problems = (mutate) => {
    const texts = committedTexts();
    const list = structuredClone(reviewedList);
    mutate(texts, list);
    return reviewedIdFileProblems({ texts, listJson: list, fixtureRows: fixture.rows });
  };
  const json = (text, fn) => { const doc = JSON.parse(text); fn(doc); return `${JSON.stringify(doc, null, 2)}\n`; };
  // A: one fake `excluded` row with a key as its object (and, a step further, the key added to the list too).
  for (const alsoList of [false, true]) {
    const found = problems((t, list) => {
      t.provenance = json(t.provenance, (d) => d.excluded.push({ kind: 'dex-pool', venue: 'cetus', object: `0x${KEY_HEX}`, reason: 'x' }));
      if (alsoList) list.files[REVIEWED_ID_PATHS.provenance] = [...list.files[REVIEWED_ID_PATHS.provenance], `0x${KEY_HEX}`].sort();
    });
    assert.ok(found.some((p) => /provenance carries a full id/.test(p)), JSON.stringify(found));
  }
  // B: key name on one line, uppercase-0X value on the next, an unknown JSON key the loader would have ignored.
  const b = problems((t) => { t.registry = t.registry.replace('"routes": [', `"HL_MAINNET_AGENT_KEY":\n    "0X${KEY_HEX}",\n  "routes": [`); });
  assert.ok(b.some((p) => /names a key/.test(p)), JSON.stringify(b));
  assert.ok(b.some((p) => /not a lowercase 0x/.test(p)), JSON.stringify(b));
  assert.ok(b.some((p) => /registry does not validate/.test(p)), 'the strict loader refuses the unknown key');
  assert.throws(() => validateSuiRouteRegistry({ ...raw, HL_MAINNET_AGENT_KEY: `0X${KEY_HEX}` }), /unknown key/);
  // C: a registry entry plus a matching provenance row, and the list updated to match: no recorded chain row.
  const fake = `0x${KEY_HEX}`;
  const c = problems((t, list) => {
    t.registry = json(t.registry, (d) => { d.routes[0].objectTypes[fake] = `${fake}::pool::Pool`; });
    t.provenance = json(t.provenance, (d) => d.objects.push({ address: fake, type: `${fake}::pool::Pool`, checks: ['shared'], usedBy: [] }));
    for (const key of ['registry', 'provenance']) list.files[REVIEWED_ID_PATHS[key]] = [...list.files[REVIEWED_ID_PATHS[key]], fake].sort();
  });
  assert.ok(c.some((p) => /has no recorded shared chain row/.test(p)), JSON.stringify(c));
  // Bare 64-hex (no 0x) and a key word anywhere are refused too.
  assert.ok(problems((t) => { t.hints = t.hints.replace('"hints": {', `"c": "${KEY_HEX}",\n  "hints": {`); }).some((p) => /hex run/.test(p)));
  assert.ok(problems((t) => { t.hints = t.hints.replace('"hints": {', '"c": "the mnemonic",\n  "hints": {'); }).some((p) => /names a key/.test(p)));
});

test('dry load from the recorded mainnet rows: one candidate per route x amount, each PTB passes the live signer policy', async () => {
  assert.equal(fixture.chainIdentifier, provenance.chain.chainIdentifier);
  assert.equal(fixture.checkpoint, provenance.chain.checkpoint);
  const { registry, entries, describe, ptbs } = await dryLoad(raw, fixture.rows, { treasury: TREASURY, checkpoint: fixture.checkpoint });
  assert.equal(entries.length, registry.routes.length * BORROW_AMOUNTS_MIST.length);
  assert.equal(entries.length, provenance.counts.candidatesPerTick);
  assert.deepEqual(describe.skipped, []);
  assert.equal(describe.candidates, entries.length);
  assert.ok(ptbs.every((p) => p.signable), JSON.stringify(ptbs.filter((p) => !p.signable)));
  for (const entry of entries) {
    // Shared objects carry the initialSharedVersion read from chain, never an invented one.
    for (const [id, isv] of entry.sharedObjects) assert.equal(isv, fixture.rows[id].owner.initialSharedVersion, `${entry.routeId} ${id}`);
    assert.equal(entry.ownedObjects.length, 0, 'routes touch shared objects only');
    const ptb = buildDeepBookLstArbPtb({ ...entry.plan, treasury: TREASURY });
    const verdict = verifySignablePtb(encodePtb(ptb), { treasury: TREASURY, allowedPackages: registry.packages, lenderPairs: registry.lenderPairs });
    assert.equal(verdict.ok, true, `${entry.routeId}: ${verdict.problems}`);
  }
});

test('the producer fails closed per route when recorded state drifts (type change, missing object)', async () => {
  const registry = validateSuiRouteRegistry(raw);
  const route = registry.routes[0];
  const poolId = [...route.objectTypes.keys()].find((id) => /::pool::Pool</.test(route.objectTypes.get(id)));
  const drifted = structuredClone(fixture.rows);
  drifted[poolId] = { ...drifted[poolId], type: drifted[poolId].type.replace('::pool::Pool<', '::pool::PoolX<') };
  let producer = createSuiLiveCandidateProducer({ registry });
  await producer.produce({ rpc: fixtureRpc(drifted), checkpoint: '1', checkpointMs: 1 });
  assert.ok(producer.describe().skipped.some((s) => s.routeId === route.id && s.reason === 'OBJECT_TYPE_MISMATCH'));
  const missing = structuredClone(fixture.rows);
  delete missing[route.flash.poolId];
  producer = createSuiLiveCandidateProducer({ registry });
  const entries = await producer.produce({ rpc: fixtureRpc(missing), checkpoint: '1', checkpointMs: 1 });
  assert.equal(entries.length, 0, 'every route borrows from the missing DeepBook pool');
  assert.ok(producer.describe().skipped.every((s) => s.reason === 'OBJECT_NOT_FOUND'));
});

test('disarmed keeper with SUI_MEV_REGISTRY_FILE set reports the registry candidates instead of NO_CANDIDATES', async () => {
  const stateDir = mkdtempSync(join(tmpdir(), 'w69-sui-registry-'));
  try {
    const sample = createSuiSampleFixture();
    const rpc = { ...sample.rpc, multiGetObjects: fixtureRpc().multiGetObjects };
    const config = loadSuiConfig({ SUI_MEV_LIVE_ARMED: '0', SUI_MEV_REGISTRY_FILE: REGISTRY_FILE, SUI_MEV_STATE_DIR: stateDir });
    assert.equal(config.liveArmed, false);
    const keeper = createSuiKeeper({ config, rpc, now: sample.now });
    const report = await keeper.tick();
    assert.equal(report.candidates, provenance.counts.candidatesPerTick);
    assert.notEqual(report.reason, 'NO_CANDIDATES');
    assert.equal(report.reason, 'ADDRESSES_REQUIRED', 'no operator configured: nothing past the count');
    assert.equal(report.submitted ?? 0, 0);
    keeper.close?.();
  } finally {
    rmSync(stateDir, { recursive: true, force: true });
  }
});

test('generator guard: only plain reads leave the generator', () => {
  for (const q of ['{ chainIdentifier checkpoint { sequenceNumber } }', '{ multiGetObjects(keys: [{address: "0x6"}]) { address } }',
    '{ packageVersions(address: "0x2", first: 1) { nodes { address } } }', '{ address(address: "0x6") { dynamicFields(first: 1) { nodes { address } } } }']) {
    assert.ok(assertGeneratorReadOnly(q).length >= 1, q);
  }
  for (const q of ['mutation { executeTransaction(transactionDataBcs: "", signatures: []) { effects { digest } } }',
    '{ simulateTransaction(transaction: {}) { effects { status } } }', '{ verifySignature(message: "", signature: "") { success } }',
    '{ epoch { epochId } }', 'query { object(address: "0x6") { address } }']) {
    assert.throws(() => assertGeneratorReadOnly(q), /refused/, q);
  }
});

test('cetus swap stage: both orientations pay the input side and destroy the empty side', () => {
  const cetus = { config: { objectId: addr('0xc1') }, flashSwap: `${addr('0xc2')}::pool::flash_swap`, repaySwap: `${addr('0xc2')}::pool::repay_flash_swap` };
  const A = `${addr('0xa1')}::lst::LST`;
  const B = SUI;
  const a2b = cetusSwapStage({ cetus, poolId: '0xd1', coinA: A, coinB: B, inputType: A });
  assert.equal(a2b.calls[1].args[2].value, true);
  assert.deepEqual(a2b.calls[4].args.slice(2), [{ call: 2 }, { call: 3 }, { call: 1, index: 2 }]);
  assert.deepEqual(a2b.calls[5].args, [{ call: 1, index: 0 }]);
  assert.deepEqual(a2b.calls[6].args, [{ call: 1, index: 1 }]);
  assert.equal(a2b.outputType, B);
  const b2a = cetusSwapStage({ cetus, poolId: '0xd1', coinA: A, coinB: B, inputType: B });
  assert.equal(b2a.calls[1].args[2].value, false);
  assert.deepEqual(b2a.calls[4].args.slice(2), [{ call: 3 }, { call: 2 }, { call: 1, index: 2 }]);
  assert.deepEqual(b2a.calls[5].args, [{ call: 1, index: 1 }]);
  assert.deepEqual(b2a.calls[6].args, [{ call: 1, index: 0 }]);
  assert.equal(b2a.outputType, A);
  assert.throws(() => cetusSwapStage({ cetus, poolId: '0xd1', coinA: A, coinB: B, inputType: `${addr('0xee')}::x::X` }), /not a pool coin/);
});
