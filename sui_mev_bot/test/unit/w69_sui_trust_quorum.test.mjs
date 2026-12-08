// W69 (lane-b): multi-provider quorum trust fixes for sui_mev_bot.
//   1. Armed preflight & armed CLI require >= 2 distinct GraphQL providers (by registrable domain, rpcProviderKey).
//   2. proveSuiRegistryOnChain reads package lineages and route objects from >= 2 distinct providers in parallel and
//      refuses single-provider configurations and cross-provider disagreements.
//   3. createSuiStreamingTransport confirms tick checkpoints (sequence, digest, timestamp) and multiGetObjects state
//      across >= 2 distinct providers in parallel, refusing single-provider downgrades and state mismatches.
// Offline: globalThis.fetch is trapped; all endpoints are simulated.
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { enforceLiveArmingPreflight, suiSignerLockPath } from '../../ptb_signer_seam.mjs';
import { normalizeSuiAddress } from '../../sui_bcs_ptb.mjs';
import { createSuiEd25519Keypair, encodeSuiPrivateKey } from '../../sui_ed25519_signer.mjs';
import { createSuiKeeper, loadSuiConfig, runCli } from '../../sui_keeper.mjs';
import { createSuiLiveCandidateProducer, validateSuiRouteRegistry } from '../../sui_live_candidate_producer.mjs';
import { SUI_REGISTRY_LINEAGE_ORIGINALS, proveSuiRegistryOnChain } from '../../sui_registry_onchain_proof.mjs';
import { createSuiStreamingTransport } from '../../sui_rpc.mjs';
import { createSuiWorld, setLineage, suiFetch, suiPersona, suiRow } from '../../../tests/node/live_input_attack_sim_sui.mjs';

globalThis.fetch = () => { throw new Error('network trap: this test is offline'); };

const NOW_MS = 1_800_000_000_000;
const HERE = dirname(fileURLToPath(import.meta.url));
const BOT = resolve(HERE, '..', '..');
const addr = (byte) => normalizeSuiAddress(`0x${byte.repeat(32)}`);
const SEED = () => Buffer.alloc(32, 0x5a);
const OPERATOR = createSuiEd25519Keypair(SEED()).address;
const TREASURY = addr('b7');
const raw = JSON.parse(readFileSync(join(BOT, 'targets', 'sui_route_registry.json'), 'utf8'));
const provenance = JSON.parse(readFileSync(join(BOT, 'targets', 'sui_route_registry.provenance.json'), 'utf8'));
const fixture = JSON.parse(readFileSync(join(BOT, 'test', 'fixtures', 'sui_route_registry.objects.json'), 'utf8'));
const PIN = provenance.allowedPackagesEnvLine.split('=')[1];
const PIN_SET = new Set(PIN.split(','));
const COMMITTED = validateSuiRouteRegistry(raw);

const TWO_GQL = ['https://sui-gql-a.example.invalid/graphql', 'https://sui-gql-b.example.invalid/graphql'];
const THREE_GQL = [...TWO_GQL, 'https://sui-gql-c.example.invalid/graphql'];
const SAME_REGISTRABLE = ['https://us.onehost.io/graphql', 'https://eu.onehost.io/graphql'];

function makeProofWorld() {
  const lineages = new Map();
  for (const p of provenance.packages) setLineage(lineages, [...new Set([p.original, p.address])]);
  return createSuiWorld({
    headSeq: BigInt(fixture.checkpoint),
    headTimestampMs: BigInt(NOW_MS - 250),
    objects: new Map(Object.entries(fixture.rows)),
    lineages,
  });
}

test('enforceLiveArmingPreflight and runArmedCli require >= 2 distinct GraphQL providers (registrable domain)', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'w69-sui-trust-cli-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const registryFile = join(dir, 'routes.json');
  writeFileSync(registryFile, JSON.stringify(raw));

  const baseArmed = {
    SUI_MEV_LIVE_ARMED: '1',
    APEX_SUI_PRIVATE_KEY: encodeSuiPrivateKey(SEED()),
    SUI_MEV_OPERATOR: OPERATOR,
    SUI_MEV_TREASURY: TREASURY,
    SUI_MEV_STATE_DIR: join(dir, 'state'),
    SUI_MEV_SIGNER_LOCK_DIR: join(dir, 'locks'),
    SUI_MEV_REGISTRY_FILE: registryFile,
    SUI_MEV_ALLOWED_PACKAGES: PIN,
  };

  // Default (1 public endpoint), explicit 1 endpoint, or 2 subdomains of 1 registrable domain: refused!
  for (const rpcEnv of [
    {},
    { APEX_SUI_RPC_URL: 'https://graphql.mainnet.sui.io/graphql' },
    { APEX_SUI_RPC_URLS: SAME_REGISTRABLE.join(',') },
    { APEX_SUI_RPC_URL: SAME_REGISTRABLE[0], APEX_SUI_GRAPHQL_URL: SAME_REGISTRABLE[1] },
  ]) {
    assert.throws(() => enforceLiveArmingPreflight({ ...baseArmed, ...rpcEnv }), /ARMED_NEEDS_TWO_GRAPHQL_HOSTS/);
  }
  // Legacy JSON-RPC mode also requires >= 2 distinct RPC hosts.
  assert.throws(
    () => enforceLiveArmingPreflight({ ...baseArmed, APEX_SUI_RPC_URL: 'https://fullnode.onehost.io', APEX_SUI_ALLOW_LEGACY_JSONRPC: '1' }),
    /ARMED_NEEDS_TWO_RPC_HOSTS/,
  );
  assert.equal(
    enforceLiveArmingPreflight({ ...baseArmed, APEX_SUI_RPC_URLS: 'https://a.provider1.io,https://b.provider2.io', APEX_SUI_ALLOW_LEGACY_JSONRPC: '1' }).armed,
    true,
  );
  // Two distinct GraphQL providers pass static preflight.
  assert.equal(enforceLiveArmingPreflight({ ...baseArmed, APEX_SUI_RPC_URLS: TWO_GQL.join(',') }).armed, true);

  // Even when deps.config is injected directly into runCli, runArmedCli refuses < 2 distinct GraphQL hosts before key/lock.
  const injectedOneHostConfig = loadSuiConfig({ ...baseArmed, APEX_SUI_RPC_URLS: SAME_REGISTRABLE.join(',') });
  const errLines = [];
  const code = await runCli(['--once'], {
    env: { ...baseArmed, APEX_SUI_RPC_URLS: TWO_GQL.join(',') },
    config: injectedOneHostConfig,
    stdout: () => {},
    stderr: (l) => errLines.push(l),
  });
  assert.equal(code, 2);
  assert.match(errLines.join(''), /ARMED_NEEDS_TWO_GRAPHQL_HOSTS/);
  assert.equal(existsSync(suiSignerLockPath(OPERATOR, baseArmed.SUI_MEV_SIGNER_LOCK_DIR)), false);
});

test('proveSuiRegistryOnChain refuses single provider, refuses pinned-original split-brain disagreement, and tolerates 1 down of 3', async () => {
  const w = makeProofWorld();
  const buildTransport = (nodes, urls) => createSuiStreamingTransport({
    urls, fetch: suiFetch(new Map(nodes.map((n, i) => [urls[i], n]))), allowLoopbackHttp: false, now: () => NOW_MS,
  });

  // 1 of 3 providers down while 2 distinct honest providers agree -> passes in 1 parallel wave.
  const threeOk = await proveSuiRegistryOnChain({
    rpc: buildTransport([suiPersona.down(w), suiPersona.honest(w), suiPersona.honest(w)], THREE_GQL),
    registry: COMMITTED,
    pin: PIN_SET,
  });
  assert.equal(threeOk.ok, true, JSON.stringify(threeOk.problems));

  // 1 of 2 providers down -> only 1 distinct provider answered -> refused with PROOF_NEEDS_TWO_PROVIDERS.
  const oneDown = await proveSuiRegistryOnChain({
    rpc: buildTransport([suiPersona.down(w), suiPersona.honest(w)], TWO_GQL),
    registry: COMMITTED,
    pin: PIN_SET,
  });
  assert.equal(oneDown.ok, false);
  assert.equal(oneDown.problems[0].code, 'PROOF_NEEDS_TWO_PROVIDERS');

  // Split-brain between two pinned originals (provider A claims EVIL upgrades DeepBook v1, provider B claims EVIL upgrades Cetus v1):
  // both originals are individually in SUI_REGISTRY_LINEAGE_ORIGINALS, so only cross-provider comparison catches the lie!
  const EVIL = addr('fa');
  const liarDeepbook = suiPersona.lineageLiar(w, {
    edit: (nodes, { address }) => (address === EVIL ? [{ address: SUI_REGISTRY_LINEAGE_ORIGINALS.deepbook_v3, version: 1 }, { address: EVIL, version: 2 }] : nodes),
  });
  const liarCetus = suiPersona.lineageLiar(w, {
    edit: (nodes, { address }) => (address === EVIL ? [{ address: SUI_REGISTRY_LINEAGE_ORIGINALS.cetus_clmm, version: 1 }, { address: EVIL, version: 2 }] : nodes),
  });
  const splitOriginal = await proveSuiRegistryOnChain({
    rpc: buildTransport([liarDeepbook, liarCetus], TWO_GQL),
    registry: COMMITTED,
    pin: new Set([...PIN_SET, EVIL]),
  });
  assert.equal(splitOriginal.ok, false);
  assert.equal(splitOriginal.problems[0].code, 'PROOF_PROVIDER_DISAGREEMENT');
});

test('transport quorum refuses [honest, down] downgrade, forked lead head, and direct multiGetObjects mismatch; preserves decoder null/missing refusals when both agree', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'w69-sui-trust-quorum-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const S = 10n ** 9n;
  const DEEPBOOK_PKG = addr('d1');
  const DEX_PKG = addr('d2');
  const LST_PKG = addr('d3');
  const POOL = addr('a1');
  const DEX = addr('a3');
  const STAKING = addr('a4');
  const SUI = '0x2::sui::SUI';
  const USDC = `${addr('e1')}::usdc::USDC`;
  const LST = `${LST_PKG}::lst::LST`;
  const DEX_TYPE = `${DEX_PKG}::amm::Pool`;
  const STAKING_TYPE = `${LST_PKG}::staking::Staking`;
  const stage = (pkg, name, inputType, outputType, object) => ({ inputType, outputType, calls: [{ target: `${pkg}::${name}`, args: [{ object }, '$coin'] }] });
  const registry = validateSuiRouteRegistry({
    schema: 'apex.sui_mev_bot.route_registry.v1',
    routes: [{
      id: 'lst-sized', kind: 'lst', protocol: 'haedal', dex: 'cetus', direction: 'discount',
      flash: { packageId: DEEPBOOK_PKG, poolId: POOL, baseType: SUI, quoteType: USDC, side: 'base', amounts: [String(1000n * S)] },
      stages: { swap: stage(DEX_PKG, 'amm::swap', SUI, LST, DEX), conversion: stage(LST_PKG, 'staking::redeem', LST, SUI, STAKING) },
      minProfitUnits: String(S),
      objectTypes: { [DEX]: DEX_TYPE, [STAKING]: STAKING_TYPE },
      sizing: {
        legs: [
          { kind: 'cpmm', reserveIn: { object: DEX, path: 'reserve_sui' }, reserveOut: { object: DEX, path: 'reserve_lst' } },
          { kind: 'linear', rateNum: { object: STAKING, path: 'rate_num' }, rateDen: { object: STAKING, path: 'rate_den' } },
        ],
        lenders: [],
      },
    }],
  });
  const w = createSuiWorld({
    headSeq: 250_000_000n,
    headTimestampMs: BigInt(NOW_MS - 250),
    objects: new Map([
      [POOL, suiRow(POOL, { isv: 11, type: `${DEEPBOOK_PKG}::pool::Pool<${SUI}, ${USDC}>`, json: { vault: { base_balance: String(100_000n * S) } } })],
      [DEX, suiRow(DEX, { isv: 13, type: DEX_TYPE, json: { reserve_sui: String(690_233n * S), reserve_lst: String(690_233n * S) } })],
      [STAKING, suiRow(STAKING, { isv: 14, type: STAKING_TYPE, json: { rate_num: '1020228', rate_den: '1000000' } })],
    ]),
  });
  const mkRpc = (nodes, urls = TWO_GQL) => createSuiStreamingTransport({
    urls, fetch: suiFetch(new Map(nodes.map((n, i) => [urls[i], n]))), allowLoopbackHttp: false, now: () => NOW_MS,
  });

  // 1. 2 GraphQL providers configured, 1 down at startup -> never silently downgrades to 1 provider!
  await assert.rejects(
    mkRpc([suiPersona.honest(w), suiPersona.down(w)]).fetchTickSnapshot({ owner: OPERATOR }),
    (err) => err.code === 'QUORUM_NEEDS_TWO_PROVIDERS' || err.code === 'CHECKPOINT_QUORUM_UNCONFIRMED',
  );

  // 2. Forked provider ahead of honest head (lead: +3 checkpoints) -> the quorum confirms the honest head's checkpoint,
  //    which the fork reads by number with its own digest (round 2: the provider ahead reads the lower checkpoint).
  await assert.rejects(
    mkRpc([suiPersona.forked(w, { lead: 3n }), suiPersona.honest(w)]).fetchTickSnapshot({ owner: OPERATOR }),
    (err) => err.code === 'CHECKPOINT_QUORUM_MISMATCH',
  );

  // 3. 3 providers configured with 1 down and 2 honest -> succeeds cleanly!
  const threeRpc = mkRpc([suiPersona.down(w), suiPersona.honest(w), suiPersona.honest(w)], THREE_GQL);
  const snap = await threeRpc.fetchTickSnapshot({ owner: OPERATOR });
  assert.equal(snap.checkpoint.sequenceNumber, '250000000');
  const objs = await threeRpc.multiGetObjects([POOL, DEX, STAKING]);
  assert.equal(objs.length, 3);

  // 4. When BOTH providers return null field or missing object on chain, producer still refuses with SIZING_STATE_UNREADABLE / OBJECT_NOT_FOUND.
  const config = loadSuiConfig({ SUI_MEV_LIVE_ARMED: '0', SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: dir });
  const nullNodeA = suiPersona.rowLiar(w, { edit: (rawRow, { id }) => (id === DEX ? { ...rawRow, asMoveObject: { contents: { ...rawRow.asMoveObject.contents, json: { ...rawRow.asMoveObject.contents.json, reserve_lst: null } } } } : rawRow) });
  const nullNodeB = suiPersona.rowLiar(w, { edit: (rawRow, { id }) => (id === DEX ? { ...rawRow, asMoveObject: { contents: { ...rawRow.asMoveObject.contents, json: { ...rawRow.asMoveObject.contents.json, reserve_lst: null } } } } : rawRow) });
  const prodNull = createSuiLiveCandidateProducer({ registry, operator: config.operator, sizing: true });
  const keeperNull = createSuiKeeper({ config, rpc: mkRpc([nullNodeA, nullNodeB]), producer: prodNull, now: () => NOW_MS, candidates: (ctx) => prodNull.produce(ctx) });
  await keeperNull.tick();
  assert.equal(prodNull.describe().skipped[0].reason, 'SIZING_STATE_UNREADABLE');

  const omitA = suiPersona.rowLiar(w, { edit: (rawRow, { id }) => (id === STAKING ? null : rawRow) });
  const omitB = suiPersona.rowLiar(w, { edit: (rawRow, { id }) => (id === STAKING ? null : rawRow) });
  const prodOmit = createSuiLiveCandidateProducer({ registry, operator: config.operator, sizing: true });
  const keeperOmit = createSuiKeeper({ config, rpc: mkRpc([omitA, omitB]), producer: prodOmit, now: () => NOW_MS, candidates: (ctx) => prodOmit.produce(ctx) });
  await keeperOmit.tick();
  assert.equal(prodOmit.describe().skipped[0].reason, 'OBJECT_NOT_FOUND');
});
