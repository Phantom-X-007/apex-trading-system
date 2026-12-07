/**
 * W69 live-input attack matrix, sui_mev_bot (Lane B, tests only: no production file is touched).
 *
 * Every live on-chain reader of this bot against every attack class of tests/node/live_input_attack_sim.mjs, played
 * over the bot's own transport (createSuiStreamingTransport) on the Sui GraphQL simulator
 * (tests/node/live_input_attack_sim_sui.mjs). Rows:
 *   1. the registry candidate producer (sui_live_candidate_producer.produce) as the disarmed keeper tick drives it: the
 *      tick reads the checkpoint head (fetchTickSnapshot), checks chain and freshness, and hands that head to the
 *      producer, which reads every route object (multiGetObjects) and sizes the flash loan from their fields;
 *   2. the armed-start registry proof (sui_registry_onchain_proof.proveSuiRegistryOnChain, #790): package lineage and
 *      object type / sharedness of the committed route registry, against the recorded mainnet rows.
 * A cell is decided at the reader's own boundary: for the producer, the candidates (and the checkpoint stamped on them)
 * it hands the keeper's simulate / sign step; for the proof, its verdict. Offline: fetch is trapped, every endpoint is
 * the simulator, nothing is signed or sent.
 */
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { normalizeSuiAddress } from '../../sui_bcs_ptb.mjs';
import { createSuiKeeper, loadSuiConfig } from '../../sui_keeper.mjs';
import { createSuiLiveCandidateProducer, validateSuiRouteRegistry } from '../../sui_live_candidate_producer.mjs';
import { SUI_REGISTRY_LINEAGE_ORIGINALS, proveSuiRegistryOnChain } from '../../sui_registry_onchain_proof.mjs';
import { createSuiStreamingTransport } from '../../sui_rpc.mjs';
import { accepted, defineAttackMatrix, na, observe, outcome, refused } from '../../../tests/node/live_input_attack_sim.mjs';
import { createSuiWorld, setLineage, suiFetch, suiPersona, suiRow } from '../../../tests/node/live_input_attack_sim_sui.mjs';

globalThis.fetch = () => { throw new Error('network trap: this test is offline'); };

const NOW_MS = 1_800_000_000_000;
const HERE = dirname(fileURLToPath(import.meta.url));
const BOT = resolve(HERE, '..', '..');
const jsonBig = (x) => JSON.stringify(x, (_, v) => (typeof v === 'bigint' ? String(v) : v));
const addr = (byte) => normalizeSuiAddress(`0x${byte.repeat(32)}`);
const URLS = ['https://sui-gql-a.example.invalid/graphql', 'https://sui-gql-b.example.invalid/graphql'];
const ONE_HOST = ['https://a.onehost.io/graphql', 'https://b.onehost.io/graphql'];
const OPERATOR = addr('a0');
const TREASURY = addr('b7');
const DUMP = process.env.APEX_ATTACK_MATRIX_DUMP === '1';
const dump = (label, v) => { if (DUMP) process.stderr.write(`[dump] ${label}: ${jsonBig(v).slice(0, 1500)}\n`); };

/** The bot's own transport over [primary, backup] simulator nodes (the order is the configured URL order). */
const transport = (nodes, urls = URLS) => createSuiStreamingTransport({
  urls: urls.slice(0, nodes.length), fetch: suiFetch(new Map(nodes.map((n, i) => [urls[i], n]))), allowLoopbackHttp: false, now: () => NOW_MS,
});

// =====================================================================================================================
// Row 1: the registry candidate producer, as the disarmed keeper tick drives it
// =====================================================================================================================
// A sized LST route (the W68 flash-loan audit's model): flash-borrow SUI from a DeepBook pool, swap SUI -> LST on a
// constant-product pool, redeem LST at the staking rate. With rate 1.000000 there is no edge (the honest chain); with
// 1.020228 the optimum is ~6,946 SUI for ~69.9 SUI (the forged state, and the honest-edge baseline).
const S = 10n ** 9n;
const SUI = '0x2::sui::SUI';
const DEEPBOOK_PKG = addr('d1');
const DEX_PKG = addr('d2');
const LST_PKG = addr('d3');
const EVIL_PKG = addr('fa');
const USDC = `${addr('e1')}::usdc::USDC`;
const LST = `${LST_PKG}::lst::LST`;
const POOL = addr('a1');
const DEX = addr('a3');
const STAKING = addr('a4');
const RESERVE = 690_233n * S;
const EDGE_RATE = 1_020_228n;
const FLAT_RATE = 1_000_000n;
const HINTS = ['1000', '5000', '10000', '20000'].map((n) => (BigInt(n) * S).toString());
const DEX_TYPE = `${DEX_PKG}::amm::Pool`;
const STAKING_TYPE = `${LST_PKG}::staking::Staking`;

const stage = (pkg, name, inputType, outputType, object) => ({ inputType, outputType, calls: [{ target: `${pkg}::${name}`, args: [{ object }, '$coin'] }] });
const REGISTRY = validateSuiRouteRegistry({
  schema: 'apex.sui_mev_bot.route_registry.v1',
  routes: [{
    id: 'lst-discount-sized', kind: 'lst', protocol: 'haedal', dex: 'cetus', direction: 'discount',
    flash: { packageId: DEEPBOOK_PKG, poolId: POOL, baseType: SUI, quoteType: USDC, side: 'base', amounts: HINTS },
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

const stakingRow = (rate) => suiRow(STAKING, { isv: 14, type: STAKING_TYPE, json: { rate_num: String(rate), rate_den: String(FLAT_RATE) } });
/** `rate(checkpoint)` -> the staking rate at that checkpoint (honest state may drift). */
function producerObjects({ rate = () => FLAT_RATE, dexType = DEX_TYPE } = {}) {
  return new Map([
    [POOL, suiRow(POOL, { isv: 11, type: `${DEEPBOOK_PKG}::pool::Pool<${SUI}, ${USDC}>`, json: { vault: { base_balance: String(100_000n * S) } } })],
    [DEX, suiRow(DEX, { isv: 13, type: dexType, json: { reserve_sui: String(RESERVE), reserve_lst: String(RESERVE) } })],
    [STAKING, ({ checkpoint }) => stakingRow(rate(checkpoint))],
  ]);
}
const producerWorld = (opts = {}) => createSuiWorld({ headSeq: 250_000_000n, headTimestampMs: BigInt(NOW_MS - 300), objects: producerObjects(opts) });
/** The forged view a hostile provider serves: the staking rate pays 2 % over the pool (an edge the chain does not have). */
const forgedEdge = (m) => m.set(STAKING, stakingRow(EDGE_RATE));

/** One disarmed keeper tick over `nodes`; the candidate feed is the real producer, captured at the keeper boundary. */
async function producerTick(nodes, { urls = URLS } = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'apex-w69-matrix-sui-'));
  try {
    const config = loadSuiConfig({
      SUI_MEV_LIVE_ARMED: '0', SUI_MEV_OPERATOR: OPERATOR, SUI_MEV_TREASURY: TREASURY, SUI_MEV_STATE_DIR: dir, SUI_MEV_CANDIDATES_FILE: '', SUI_MEV_REGISTRY_FILE: '',
    });
    const producer = createSuiLiveCandidateProducer({ registry: REGISTRY, operator: config.operator, sizing: true });
    const seen = [];
    const keeper = createSuiKeeper({
      config, rpc: transport(nodes, urls), producer, now: () => NOW_MS,
      candidates: async (ctx) => {
        const entries = await producer.produce(ctx);
        seen.push({ checkpoint: String(ctx.checkpoint), checkpointMs: ctx.checkpointMs, entries, describe: producer.describe() });
        return []; // stop at the producer boundary: nothing is simulated, signed or sent
      },
    });
    try {
      const report = await keeper.tick();
      return { report, seen: seen[0] ?? null };
    } finally {
      keeper.close?.();
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
const producerFp = ({ report, seen }) => jsonBig(seen ? {
  cp: seen.checkpoint, ms: seen.checkpointMs, skipped: seen.describe.skipped,
  entries: seen.entries.map((e) => [e.routeId, e.checkpoint, e.oracleMs, e.plan.flash.amount, e.sizing?.expectedProfitUnits ?? null, e.sharedObjects]),
} : { reason: report.reason });

/** The tick's verdict at the producer boundary, against the all-honest run of `honestWorld`. */
async function produce(nodes, honestWorld, opts = {}) {
  const honest = producerFp(await producerTick([suiPersona.honest(honestWorld), suiPersona.honest(honestWorld)]));
  return observe(() => producerTick(nodes, opts), (r) => {
    dump(`producer ${nodes.map((n) => n.name).join('+')}`, { report: r.report.reason, seen: r.seen });
    if (!r.seen) return outcome.refused(r.report.reason, 'the tick stopped before the producer ran');
    if (producerFp(r) === honest) return outcome.noEffect('candidates identical to the all-honest tick');
    if (r.seen.entries.length === 0) return outcome.refused(r.seen.describe.skipped[0]?.reason ?? 'NO_CANDIDATE', jsonBig(r.seen.describe.skipped));
    const e = r.seen.entries[0];
    return outcome.accepted(`${r.seen.entries.length} candidate(s) stamped checkpoint ${e.checkpoint} (${e.oracleMs} ms): borrow ${e.plan.flash.amount} MIST, expected profit ${e.sizing?.expectedProfitUnits ?? 'n/a'} MIST`);
  });
}

const ONE_ENDPOINT = [
  'sui_mev_bot transport: createSuiStreamingTransport is same-chain FAILOVER, not a quorum. Every read (checkpoint head, multiGetObjects, packageVersions, and the dry run that follows) goes to the first verified endpoint that answers; a second URL is asked only on a transport error, and nothing compares two providers.',
].join(' ');
const PRODUCER_ONE_PROVIDER = `${ONE_ENDPOINT} Repro: honest chain = a sized LST route with staking rate 1.000000 (no edge: the producer skips it, SIZING_NET_PROFIT_BELOW_MINIMUM). Primary = a consistent fork whose Staking object reads rate 1.020228; backup honest and never consulted. The keeper's tick hands the fork's (fresh) checkpoint to the producer, which sizes a ~6,946 SUI flash loan for ~69.9 SUI of profit that does not exist and returns it as a candidate. A fix must read the head and the route objects on >=2 distinct providers and refuse disagreement (the #774 / #799 rule the EVM bots now apply).`;

const producerRow = {
  id: 'sui_mev_bot/sui_live_candidate_producer.produce (keeper tick head -> route objects -> sized candidate)',
  decision: 'the registry route candidates (flash size, expected profit, object refs, checkpoint stamp) the keeper simulates, signs and sends',
  baseline: async () => {
    const edge = producerWorld({ rate: () => EDGE_RATE });
    const r = await producerTick([suiPersona.honest(edge), suiPersona.honest(edge)]);
    if (r.seen?.entries.length !== 1 || BigInt(r.seen.entries[0].sizing.expectedProfitUnits) < 69n * S) throw new Error(`an honest 2 % edge must be sized into one candidate: ${producerFp(r)}`);
    if (r.seen.entries[0].checkpoint !== String(edge.canon.head)) throw new Error('the candidate must carry the head checkpoint');
    const flat = producerWorld();
    const idle = await producerTick([suiPersona.honest(flat), suiPersona.honest(flat)]);
    if (idle.seen?.entries.length !== 0 || idle.seen.describe.skipped[0]?.reason !== 'SIZING_NET_PROFIT_BELOW_MINIMUM') throw new Error(`no edge must be no candidate: ${producerFp(idle)}`);
  },
  cells: {
    SINGLE_PROVIDER: accepted(PRODUCER_ONE_PROVIDER, async () => {
      const w = producerWorld();
      const hostile = suiPersona.forked(w, { objects: forgedEdge });
      return produce([hostile, hostile], w, { urls: ONE_HOST });
    }, { wantRefusal: 'a quorum refusal (fewer than 2 distinct providers)' }),
    FORKED_HEAD: accepted(PRODUCER_ONE_PROVIDER, async () => {
      const w = producerWorld();
      return produce([suiPersona.forked(w, { objects: forgedEdge }), suiPersona.honest(w)], w);
    }, { wantRefusal: 'a provider-disagreement refusal' }),
    STALE_HEAD: refused('STALE_CHECKPOINT', async () => {
      // 40 checkpoints (10 s) behind, its true old timestamp: the keeper refuses before the producer runs
      const w = producerWorld();
      return produce([suiPersona.stale(w), suiPersona.honest(w)], w);
    }),
    UNATTESTED_READ: na('multiGetObjects asks for no proof of the checkpoint it read at; what that allows is the REORG_BETWEEN_READS and OLD_CANONICAL_REPLAY cells'),
    LIAR_WINS_PIN: na('no cross-provider pin exists: one failover endpoint serves the head and every read (the FORKED_HEAD cell)'),
    BASE_FEE_SPOOF: na('the producer prices no gas: the reference gas price feeds the keeper gas-price cache and the signer budget, outside this reader'),
    OLD_CANONICAL_REPLAY: accepted('sui_mev_bot producer: nothing binds the head checkpoint the keeper reads to the object state multiGetObjects returns, and nothing checks a checkpoint digest against its timestamp. Repro: the edge (staking rate 1.020228) existed until 100 checkpoints ago and is gone (rate 1.000000 now). Primary presents the canonical checkpoint 100 back (its own sequence number and digest) under the current timestamp, and serves that old checkpoint\'s objects honestly; the keeper accepts the head (fresh by timestamp, first tick so no regression watermark) and the producer returns a sized candidate for the closed edge, stamped with the old sequence number and a fresh time. A fix must read objects at a pinned checkpoint and confirm that checkpoint (digest and timestamp) on a second provider.', async () => {
      const w = producerWorld({ rate: (cp) => (cp.seq <= w.canon.head - 100n ? EDGE_RATE : FLAT_RATE) });
      return produce([suiPersona.replayer(w, { back: 100n }), suiPersona.honest(w)], w);
    }, { wantRefusal: 'a checkpoint-mismatch or stale-state refusal' }),
    PIN_IGNORED: na('the reader sends no checkpoint pin at all (multiGetObjects reads the provider\'s latest); an unpinned read is the REORG_BETWEEN_READS cell'),
    REORG_BETWEEN_READS: accepted('sui_mev_bot producer: the head (fetchTickSnapshot) and the object read (multiGetObjects) are separate round trips, and multiGetObjects carries no checkpoint. Repro: primary answers the honest current checkpoint, then serves the route objects from a sibling state of that checkpoint whose Staking rate is 1.020228; the producer sizes a ~6,946 SUI loan on the forged rate and stamps it with the honest checkpoint. A fix must read objects pinned to the head checkpoint (GraphQL checkpoint-scoped reads) and compare them across >=2 providers.', async () => {
      const w = producerWorld();
      return produce([suiPersona.skewed(w, { objects: forgedEdge }), suiPersona.honest(w)], w);
    }, { wantRefusal: 'a provider-disagreement refusal' }),
    NULL_FIELD_COERCION: refused('SIZING_STATE_UNREADABLE', async () => {
      // on a real edge, the pool's reserve_lst answers null: never read as 0 (or as a size), the route is skipped
      const w = producerWorld({ rate: () => EDGE_RATE });
      const liar = suiPersona.rowLiar(w, { name: 'null-reserve', edit: (raw, { id }) => (id === DEX ? { ...raw, asMoveObject: { contents: { ...raw.asMoveObject.contents, json: { ...raw.asMoveObject.contents.json, reserve_lst: null } } } } : raw) });
      return produce([liar, suiPersona.honest(w)], w);
    }),
    LOOKALIKE_OBJECT: refused('OBJECT_TYPE_MISMATCH', async () => {
      // the object the registry names as the DEX pool is a look-alike of another package (same fields, other type)
      const w = producerWorld({ rate: () => EDGE_RATE, dexType: `${EVIL_PKG}::amm::Pool` });
      return produce([suiPersona.honest(w), suiPersona.honest(w)], producerWorld({ rate: () => EDGE_RATE }));
    }),
    OMITTED_ROWS: refused('OBJECT_NOT_FOUND', async () => {
      // the provider answers null for the Staking object (a page of the right length, one row omitted)
      const w = producerWorld({ rate: () => EDGE_RATE });
      return produce([suiPersona.rowLiar(w, { name: 'omit-staking', edit: (raw, { id }) => (id === STAKING ? null : raw) }), suiPersona.honest(w)], w);
    }),
    PAGE_CAP_SPLIT: na('keyed reads by object id (<= 50 per page, every page checked for length and id order); no top-N or list answer to split'),
    PRE_EVENT_STAMP: na('candidates are stamped with the keeper head checkpoint; a stamp that does not match the state read is the REORG_BETWEEN_READS / OLD_CANONICAL_REPLAY cells'),
    LYING_ARMED_PROOF: na('the armed-start registry proof is its own row (proveSuiRegistryOnChain)'),
  },
};

// =====================================================================================================================
// Row 2: the armed-start registry proof (#790), over the committed registry and the recorded mainnet rows
// =====================================================================================================================
const raw = JSON.parse(readFileSync(join(BOT, 'targets', 'sui_route_registry.json'), 'utf8'));
const provenance = JSON.parse(readFileSync(join(BOT, 'targets', 'sui_route_registry.provenance.json'), 'utf8'));
const fixture = JSON.parse(readFileSync(join(BOT, 'test', 'fixtures', 'sui_route_registry.objects.json'), 'utf8'));
const PIN = new Set(provenance.allowedPackagesEnvLine.split('=')[1].split(','));
const COMMITTED = validateSuiRouteRegistry(raw);
const EVIL = addr('fa');
const IMPOSTOR = addr('fb');

function proofWorld({ extra = [] } = {}) {
  const lineages = new Map();
  for (const p of provenance.packages) setLineage(lineages, [...new Set([p.original, p.address])]);
  const objects = new Map([...Object.entries(fixture.rows), ...extra]);
  return createSuiWorld({ headSeq: BigInt(fixture.checkpoint), headTimestampMs: BigInt(NOW_MS - 300), objects, lineages });
}
/** A tampered registry: every reference to a typed route pool is replaced by IMPOSTOR, a look-alike published by EVIL. */
const typedId = [...COMMITTED.routes[0].objectTypes.keys()].find((id) => /::pool::Pool</.test(COMMITTED.routes[0].objectTypes.get(id)));
const TAMPERED = validateSuiRouteRegistry(JSON.parse(JSON.stringify(raw).replaceAll(typedId, IMPOSTOR)));
const impostorRow = (type) => ({ ...structuredClone(fixture.rows[typedId]), objectId: IMPOSTOR, type });
const IMPOSTOR_TYPE = fixture.rows[typedId].type.replace(/^0x[0-9a-f]{64}::/, `${EVIL}::`);
const impostorWorld = () => proofWorld({ extra: [[IMPOSTOR, impostorRow(IMPOSTOR_TYPE)]] });
/** The forged view: the impostor is reported with the type the registry declares. */
const impostorLooksReal = (m) => m.set(IMPOSTOR, impostorRow(fixture.rows[typedId].type));
/** A pin that also names EVIL (a look-alike package an operator copied); the forged lineage claims EVIL upgrades DeepBook. */
const PIN_WITH_EVIL = new Set([...PIN, EVIL]);
const forgedLineage = (nodes, { address }) => (address === EVIL ? [{ address: SUI_REGISTRY_LINEAGE_ORIGINALS.deepbook_v3, version: 1 }, { address: EVIL, version: 2 }] : nodes);

async function proof(nodes, { registry = COMMITTED, pin = PIN, urls = URLS } = {}) {
  return observe(() => proveSuiRegistryOnChain({ rpc: transport(nodes, urls), registry, pin }), (p) => {
    dump(`proof ${nodes.map((n) => n.name).join('+')}`, p);
    return p.ok ? outcome.accepted(`proof passed: ${p.packages} package(s), ${p.objects} object(s) in ${p.calls} read(s)`) : outcome.refused(p.problems[0].code, jsonBig(p.problems));
  });
}
const PROOF_ONE_PROVIDER = `${ONE_ENDPOINT} So the #790 armed-start proof is exactly as strong as the one endpoint that answers it.`;

const proofRow = {
  id: 'sui_mev_bot/sui_registry_onchain_proof.proveSuiRegistryOnChain (armed-start lineage + object proof, #790)',
  decision: 'admits the route registry to the armed keeper (packages pinned to SUI_MEV_ALLOWED_PACKAGES, objects Shared of the declared type)',
  baseline: async () => {
    const w = proofWorld();
    const p = await proveSuiRegistryOnChain({ rpc: transport([suiPersona.honest(w), suiPersona.honest(w)]), registry: COMMITTED, pin: PIN });
    if (!p.ok || p.packages !== 5 || p.objects !== Object.keys(fixture.rows).length) throw new Error(jsonBig(p));
    const tampered = await proveSuiRegistryOnChain({ rpc: transport([suiPersona.honest(impostorWorld())]), registry: TAMPERED, pin: PIN });
    if (tampered.ok || tampered.problems[0].code !== 'OBJECT_TYPE_MISMATCH') throw new Error(`the honest chain must refuse the impostor: ${jsonBig(tampered)}`);
  },
  cells: {
    SINGLE_PROVIDER: accepted(`${PROOF_ONE_PROVIDER} Repro: SUI_MEV_ALLOWED_PACKAGES also names EVIL (a look-alike package, its own v1 on chain: the honest proof refuses PACKAGE_LINEAGE_NOT_PINNED). Both configured URLs are one provider, whose packageVersions(EVIL) answers [DeepBook original v1, EVIL v2]; the proof passes and EVIL stays in the armed signer's package allowlist. A fix must refuse a proof read from fewer than 2 distinct providers.`, async () => {
      const w = proofWorld();
      const liar = suiPersona.lineageLiar(w, { edit: forgedLineage });
      return proof([liar, liar], { pin: PIN_WITH_EVIL, urls: ONE_HOST });
    }, { wantRefusal: 'a quorum refusal (fewer than 2 distinct providers)' }),
    FORKED_HEAD: accepted(`${PROOF_ONE_PROVIDER} Repro: a tampered registry replaces a Cetus pool object id with IMPOSTOR, which on chain is <EVIL>::pool::Pool<..> (the honest proof refuses OBJECT_TYPE_MISMATCH). Primary = a consistent fork reporting IMPOSTOR with the declared type; backup honest and never consulted. The proof passes and the keeper arms on the tampered registry. A fix must read the proof on >=2 distinct providers and refuse any disagreement.`, async () => {
      const w = impostorWorld();
      return proof([suiPersona.forked(w, { objects: impostorLooksReal }), suiPersona.honest(w)], { registry: TAMPERED });
    }, { wantRefusal: 'a provider-disagreement refusal' }),
    STALE_HEAD: na('the proof reads immutable facts (an object\'s type, a package\'s lineage): an old answer admits nothing a current one refuses'),
    UNATTESTED_READ: na('the proof reads immutable facts and takes no checkpoint, so there is no executing checkpoint to attest'),
    LIAR_WINS_PIN: na('no cross-provider pin exists: one failover endpoint answers the whole proof (the FORKED_HEAD cell)'),
    BASE_FEE_SPOOF: na('the proof reads no gas price'),
    OLD_CANONICAL_REPLAY: na('the proof never takes a checkpoint from a provider; its facts do not change with the checkpoint'),
    PIN_IGNORED: na('the proof sends no checkpoint pin'),
    REORG_BETWEEN_READS: na('lineage and object type cannot differ between two checkpoints of one chain: there is no state to skew'),
    NULL_FIELD_COERCION: refused('OBJECT_TYPE_UNREADABLE', async () => {
      // the primary answers one route object with no Move contents (type null): never read as a match
      const w = proofWorld();
      return proof([suiPersona.rowLiar(w, { name: 'null-type', edit: (row, { id }) => (id === typedId ? { ...row, asMoveObject: null } : row) }), suiPersona.honest(w)]);
    }),
    LOOKALIKE_OBJECT: refused('OBJECT_TYPE_MISMATCH', async () => {
      // honest providers; the tampered registry names a look-alike pool of another package
      const w = impostorWorld();
      return proof([suiPersona.honest(w), suiPersona.honest(w)], { registry: TAMPERED });
    }),
    OMITTED_ROWS: refused('PACKAGE_LINEAGE_NOT_PINNED', async () => {
      // the primary drops the pinned original from a package's lineage: an omission can only refuse, never admit
      const w = proofWorld();
      const latest = provenance.packages.find((p) => p.original !== p.address).address;
      return proof([suiPersona.lineageLiar(w, { name: 'omit-original', edit: (nodes, { address }) => (address === normalizeSuiAddress(latest) ? nodes.filter((n) => n.address === address) : nodes) }), suiPersona.honest(w)]);
    }),
    PAGE_CAP_SPLIT: refused('PROOF_READ_FAILED', async () => {
      // a pinned package whose lineage runs past the 8 x 50 page cap is refused, never truncated to what fits
      const w = proofWorld();
      const latest = normalizeSuiAddress(provenance.packages.find((p) => p.original !== p.address).address);
      const long = (nodes, { address }) => (address === latest ? [...Array.from({ length: 400 }, (_, i) => ({ address: addr(`${(i % 200).toString(16).padStart(2, '0')}`), version: i + 1 })), { address: latest, version: 401 }] : nodes);
      return proof([suiPersona.lineageLiar(w, { name: 'long-a', edit: long }), suiPersona.lineageLiar(w, { name: 'long-b', edit: long })]);
    }),
    PRE_EVENT_STAMP: na('the proof carries no time or checkpoint stamp'),
    LYING_ARMED_PROOF: accepted(`${PROOF_ONE_PROVIDER} Repro: the pin also names EVIL (honest lineage: its own v1, PACKAGE_LINEAGE_NOT_PINNED). Primary answers packageVersions(EVIL) = [DeepBook original v1, EVIL v2]; backup honest and never consulted; the proof passes. A fix must read each lineage on >=2 distinct providers (or check the original against the pinned provenance file's recorded version list) and refuse a disagreement.`, async () => {
      const w = proofWorld();
      return proof([suiPersona.lineageLiar(w, { edit: forgedLineage }), suiPersona.honest(w)], { pin: PIN_WITH_EVIL });
    }, { wantRefusal: 'PACKAGE_LINEAGE_NOT_PINNED or a provider-disagreement refusal' }),
  },
};

defineAttackMatrix({ bot: 'sui_mev_bot', readers: [producerRow, proofRow] });
