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
  BORROW_AMOUNTS_MIST, MIN_PROFIT_MIST, assertGeneratorReadOnly, cetusSwapStage, dryLoad,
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
  // The registry alone forms the allowlist; the pinned form, when an operator wants it, parses to exactly the same set.
  assert.deepEqual([...loadSuiRouteRegistry({ file: resolve(REPO, registryPath) }).packages].sort(), provenance.allowedPackages);
  assert.ok(provenance.allowedPackagesEnvLine.startsWith('SUI_MEV_ALLOWED_PACKAGES=0x'));
  assert.deepEqual([...parseAllowedPackages(provenance.allowedPackagesEnvLine.split('=')[1])].sort(), provenance.allowedPackages);
  // Arming preflight accepts the registry as the package allowlist (static gates only; no key is loaded here).
  assert.doesNotThrow(() => enforceLiveArmingPreflight({
    SUI_MEV_LIVE_ARMED: '1', APEX_SUI_PRIVATE_KEY_FILE: '/nonexistent/never-read', SUI_MEV_OPERATOR: `0x${'a'.repeat(64)}`,
    SUI_MEV_TREASURY: `0x${'c'.repeat(64)}`, SUI_MEV_REGISTRY_FILE: registryPath, SUI_MEV_ALLOWED_PACKAGES: '',
  }));
});

// apex/security_audit.py REVIEWED_PUBLIC_SUI_ID_FILES waives the 0x 64-hex rule for these three files only. This test is
// the compensating control: every 64-hex value in them must be a public id the generator verified on chain.
test('every 0x 64-hex value in the reviewed Sui data files is a chain-verified public id', () => {
  const HEX = /0x[0-9a-fA-F]{64}/g;
  const hexIn = (text) => new Set((String(text).match(HEX) ?? []).map((h) => h.toLowerCase()));
  const verified = new Set();
  const add = (text) => { for (const h of hexIn(text)) verified.add(h); };
  for (const p of provenance.packages) { add(p.address); add(p.original); }
  for (const o of provenance.objects) { add(o.address); add(o.type); }
  for (const f of provenance.functions) { add(f.target); add(JSON.stringify(f.parameters)); add(JSON.stringify(f.returns)); }
  add(provenance.flashLender.primary.object); add(provenance.flashLender.primary.poolInnerField);
  for (const l of provenance.flashLender.verifiedButUnused) add(l.object);
  // Excluded rows name objects / coin types read from chain and refused, never written to the registry.
  for (const e of provenance.excluded) { add(e.object); add(e.coinType); }
  for (const [id, row] of Object.entries(fixture.rows)) { add(id); add(row?.type); }
  const registryText = readFileSync(REGISTRY_FILE, 'utf8');
  const registryStrict = new Set();
  for (const p of provenance.packages) registryStrict.add(p.address);
  for (const o of provenance.objects) { registryStrict.add(o.address); for (const h of hexIn(o.type)) registryStrict.add(h); }
  for (const f of provenance.functions) for (const h of hexIn(JSON.stringify([f.parameters, f.returns]))) registryStrict.add(h);
  for (const h of hexIn(registryText)) assert.ok(registryStrict.has(h), `registry id ${h} has no verified provenance row`);
  const hints = readFileSync(join(BOT, 'targets', 'sui_registry_hints.json'), 'utf8');
  // Every hint id was read on chain by the generator (provenance.hints names the check), and nothing else is in the file.
  const hintRows = new Map(provenance.hints.map((h) => [h.id, h]));
  for (const h of hexIn(hints)) {
    assert.ok(hintRows.has(h), `hint ${h} has no on-chain check row`);
    assert.ok(hintRows.get(h).check.length > 10, `hint ${h} check is described`);
  }
  for (const h of provenance.hints) { add(h.id); add(h.check); }
  const provText = readFileSync(join(BOT, 'targets', 'sui_route_registry.provenance.json'), 'utf8');
  for (const h of hexIn(provText)) assert.ok(verified.has(h), `provenance id ${h} is not in any verified / excluded field`);
  // No key-shaped field anywhere in the three files.
  for (const text of [registryText, provText, hints]) assert.doesNotMatch(text, /private[_-]?key|secret[_-]?key|suiprivkey/i);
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
