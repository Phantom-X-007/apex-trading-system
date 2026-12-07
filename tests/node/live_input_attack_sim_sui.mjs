/**
 * W69 live-input attack matrix: the Sui GraphQL transport of the shared adversarial simulator (test helper, not a test).
 *
 * The cell model, attack classes and matrix runner are tests/node/live_input_attack_sim.mjs; this module adds the one
 * transport the Sui bot reads chain state through: Sui GraphQL (the live schema sui_mev_bot/sui_rpc.mjs queries). It
 * answers exactly the operations that client sends, by operation name:
 *   ApexChainId, ApexCheckpointHeader, ApexTickSnapshot, ApexCheckpointBySeq, ApexRefGasPrice, ApexBalance,
 *   ApexMultiGetObjects, ApexPackageVersions
 * Anything else is a GraphQL error (so a reader that grows a new read cannot silently pass through a stub).
 *
 * World: a checkpoint-indexed chain. A checkpoint has a sequence number, a timestamp (ms), a digest and the epoch's
 * reference gas price; an object's row is evaluated AT a checkpoint (so honest state can drift and a read at the wrong
 * checkpoint shows); a package's lineage is the list of its versions. A fork shares every checkpoint below `forkAt` and
 * has its own digests (and, when given, its own objects / lineages) from there up.
 *
 * Personas (each one lie, everything else honest) are in `suiPersona`; `suiFetch` routes URLs to nodes for the bot's
 * own transport (`createSuiStreamingTransport({ fetch })`). Imports nothing from the code under test. No network, no
 * keys, no clock of its own.
 */
import { createHash } from 'node:crypto';

export const SUI_MAINNET_CHAIN = '35834a8a';
export const SUI_COIN = '0x0000000000000000000000000000000000000000000000000000000000000002::sui::SUI';

const B58 = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
function base58(bytes) {
  let n = BigInt(`0x${Buffer.from(bytes).toString('hex')}`);
  let out = '';
  while (n > 0n) { out = B58[Number(n % 58n)] + out; n /= 58n; }
  for (const b of bytes) { if (b !== 0) break; out = `1${out}`; }
  return out;
}
/** A deterministic base58 32-byte digest (the shape of a Sui object / checkpoint / transaction digest). */
export const suiDigest = (label) => base58(createHash('sha256').update(`apex-attack-sim-sui|${label}`).digest());
const normId = (id) => `0x${String(id).toLowerCase().replace(/^0x/, '').padStart(64, '0')}`;

/** A normalized object row (the shape `normalizeGraphqlObject` returns): Shared by default. */
export const suiRow = (objectId, { isv = '1', version = '900', type, json, owner = null }) => ({
  objectId: normId(objectId), version: String(version), digest: suiDigest(`obj|${normId(objectId)}|${version}`),
  owner: owner ?? { kind: 'Shared', initialSharedVersion: String(isv) }, type, json,
});

/** The GraphQL wire shape of a normalized row (null stays null). */
export function graphqlObject(row) {
  if (!row) return null;
  const o = row.owner ?? {};
  const owner = o.kind === 'Shared' ? { __typename: 'Shared', initialSharedVersion: o.initialSharedVersion }
    : o.kind === 'AddressOwner' ? { __typename: 'AddressOwner', address: { address: o.address } }
      : o.kind === 'ObjectOwner' ? { __typename: 'ObjectOwner', address: { address: o.parentOwner } }
        : o.kind ? { __typename: o.kind } : null;
  return {
    address: row.objectId, version: row.version, digest: row.digest, owner,
    asMoveObject: row.type === null && row.json === null ? null : { contents: { type: { repr: row.type }, json: row.json } },
  };
}

// =====================================================================================================================
// World and views
// =====================================================================================================================
class SuiView {
  constructor({ world, label, parent = null, forkAt = null, objects, lineages, head, referenceGasPrice = null }) {
    Object.assign(this, { world, label, parent, forkAt, objects, lineages, head, referenceGasPrice });
  }

  checkpoint(seq) {
    const s = BigInt(seq);
    if (s < 0n) return null;
    if (this.parent && s < this.forkAt) return this.parent.checkpoint(s);
    const w = this.world;
    return {
      seq: s,
      digest: suiDigest(`cp|${w.chainId}|${this.label}|${s}`),
      timestampMs: w.headTimestampMs - (w.headSeq - s) * w.intervalMs,
      epoch: w.epoch,
      referenceGasPrice: this.referenceGasPrice ?? w.referenceGasPrice,
      view: this,
    };
  }

  headCheckpoint() {
    return this.checkpoint(this.head);
  }

  /** The row of `id` at checkpoint `cp` of this view (a row factory receives { checkpoint, view }). */
  object(id, cp) {
    const v = cp.view ?? this;
    const entry = v.objects.get(normId(id));
    if (entry === undefined) return null;
    const row = typeof entry === 'function' ? entry({ checkpoint: cp, view: v }) : entry;
    return row ? structuredClone(row) : null;
  }

  lineage(pkg) {
    const id = normId(pkg);
    const nodes = this.lineages.get(id);
    return nodes ? structuredClone(nodes) : [{ address: id, version: 1 }]; // a package nobody upgraded is its own v1
  }
}

/**
 * createSuiWorld({ chainId, headSeq, headTimestampMs, intervalMs, epoch, referenceGasPrice, objects, lineages,
 * balanceMist }) -> world
 *   world.canon                          the honest chain (a SuiView); world.advance(k) adds k checkpoints
 *   world.fork(label, { depth, objects, lineages, referenceGasPrice, lead })
 *                                        a consistent fork: shares history below head - depth + 1, own digests above;
 *                                        `objects(map)` / `lineages(map)` edit copies of the honest maps (forged state)
 * `objects`: Map(id -> row | ({ checkpoint, view }) => row | null). `lineages`: Map(pkg -> [{ address, version }]),
 * one entry per version address of the lineage.
 */
export function createSuiWorld({
  chainId = SUI_MAINNET_CHAIN, headSeq = 250_000_000n, headTimestampMs, intervalMs = 250n, epoch = '900', referenceGasPrice = '750',
  objects = new Map(), lineages = new Map(), balanceMist = 50n * 10n ** 9n,
} = {}) {
  if (headTimestampMs === undefined) throw new TypeError('createSuiWorld needs headTimestampMs (the simulator has no clock of its own)');
  const norm = (m) => new Map([...m].map(([k, v]) => [normId(k), v]));
  const world = { chainId, headSeq: BigInt(headSeq), headTimestampMs: BigInt(headTimestampMs), intervalMs: BigInt(intervalMs), epoch: String(epoch), referenceGasPrice: String(referenceGasPrice), balanceMist: BigInt(balanceMist) };
  world.canon = new SuiView({ world, label: 'canon', objects: norm(objects), lineages: norm(lineages), head: world.headSeq });
  world.advance = (k = 1n) => {
    world.canon.head += BigInt(k);
    return world.canon.headCheckpoint();
  };
  world.fork = (label, { depth = 1n, objects: editObjects = null, lineages: editLineages = null, referenceGasPrice: rgp = null, lead = 0n } = {}) => {
    const o = new Map(world.canon.objects);
    const l = new Map(world.canon.lineages);
    if (typeof editObjects === 'function') editObjects(o);
    if (typeof editLineages === 'function') editLineages(l);
    return new SuiView({ world, label, parent: world.canon, forkAt: world.canon.head - BigInt(depth) + 1n, objects: norm(o), lineages: norm(l), head: world.canon.head + BigInt(lead), referenceGasPrice: rgp });
  };
  return world;
}

/** Set one version list as the lineage of every version address in it (what packageVersions answers for any of them). */
export function setLineage(map, versions) {
  const nodes = versions.map((address, i) => ({ address: normId(address), version: i + 1 }));
  for (const n of nodes) map.set(n.address, nodes);
  return map;
}

const checkpointJson = (cp) => ({
  sequenceNumber: Number(cp.seq), timestamp: new Date(Number(cp.timestampMs)).toISOString(), digest: cp.digest,
  epoch: { epochId: Number(cp.epoch), referenceGasPrice: String(cp.referenceGasPrice) },
});

export class SuiTransportDown extends Error {
  constructor(message = 'connection refused') { super(message); this.transport = true; }
}

// =====================================================================================================================
// One node of a view
// =====================================================================================================================
/**
 * createSuiNode({ view, name, hooks }) -> node. node.graphql(query, variables) answers { data } | { errors } or throws
 * SuiTransportDown; node.log holds every operation. Hooks (all optional; each is one way to lie):
 *   request(op, variables)            -> { data } | { errors } to answer anything; throw SuiTransportDown
 *   head(view)                        -> the checkpoint this node treats as its latest (a lagging node)
 *   claim(json, { checkpoint })       -> the checkpoint header JSON it REPORTS (state is still read honestly)
 *   readAt({ checkpoint, head })      -> the checkpoint (of any view) its object reads execute at (skew, replay,
 *                                        a node ignoring the pin); `checkpoint` is the key's `atCheckpoint` (else head)
 *   row(raw, { id, checkpoint })      -> rewrite one multiGetObjects row (GraphQL wire shape; null = omitted)
 *   lineageOut(nodes, { address })    -> rewrite a packageVersions answer (all pages, before paging)
 *   gasPrice(rgp)                     -> the reference gas price it reports for the epoch
 */
export function createSuiNode({ view, name = 'node', hooks = {} } = {}) {
  const log = [];
  const headOf = () => (hooks.head ? hooks.head(view) : view.headCheckpoint());
  const header = (cp) => (hooks.claim ? hooks.claim(checkpointJson(cp), { checkpoint: cp }) : checkpointJson(cp));
  const rgp = (cp) => (hooks.gasPrice ? hooks.gasPrice(String(cp.referenceGasPrice)) : String(cp.referenceGasPrice));

  async function graphql(query, variables = {}) {
    const op = /^\s*(?:query|mutation)\s+(\w+)/.exec(String(query))?.[1] ?? '?';
    log.push({ op, variables });
    if (hooks.request) {
      const over = await hooks.request(op, variables);
      if (over !== undefined) return over;
    }
    const head = headOf();
    switch (op) {
      case 'ApexChainId':
        return { data: { chainIdentifier: view.world.chainId } };
      case 'ApexCheckpointHeader':
        return { data: { checkpoint: header(head) } };
      case 'ApexTickSnapshot':
        return { data: { checkpoint: header(head), address: { balance: { totalBalance: String(view.world.balanceMist), coinType: { repr: variables.coinType } } } } };
      case 'ApexCheckpointBySeq': {
        const s = BigInt(variables.seq);
        return { data: { checkpoint: s > head.seq ? null : checkpointJson(view.checkpoint(s)) } };
      }
      case 'ApexRefGasPrice':
        return { data: { epoch: { epochId: Number(head.epoch), referenceGasPrice: rgp(head) } } };
      case 'ApexBalance':
        return { data: { address: { balance: { totalBalance: String(view.world.balanceMist), coinType: { repr: variables.coinType } } } } };
      case 'ApexMultiGetObjects': {
        // `ObjectKey.atCheckpoint` (as the live schema): the object as of that checkpoint; past this node's head an error
        const keys = variables.keys ?? [];
        const future = keys.find((k) => k.atCheckpoint !== undefined && k.atCheckpoint !== null && BigInt(k.atCheckpoint) > head.seq);
        if (future) return { data: { multiGetObjects: keys.map(() => null) }, errors: [{ message: `Checkpoint ${future.atCheckpoint} in the future` }] };
        const rows = keys.map(({ address, atCheckpoint }) => {
          const pinned = atCheckpoint === undefined || atCheckpoint === null ? head : (head.view ?? view).checkpoint(BigInt(atCheckpoint));
          const at = hooks.readAt ? hooks.readAt({ checkpoint: pinned, head }) : pinned;
          const raw = graphqlObject((at.view ?? view).object(address, at));
          return hooks.row ? hooks.row(raw, { id: normId(address), checkpoint: at }) : raw;
        });
        // as the live schema: the root `checkpoint` is the node's head, whatever the keys are pinned to
        return { data: { checkpoint: { sequenceNumber: Number(head.seq) }, multiGetObjects: rows } };
      }
      case 'ApexPackageVersions': {
        let nodes = (head.view ?? view).lineage(variables.address);
        if (hooks.lineageOut) nodes = hooks.lineageOut(nodes, { address: normId(variables.address) }) ?? nodes;
        const from = variables.after ? Number(variables.after) : 0;
        const page = nodes.slice(from, from + 50);
        const more = from + 50 < nodes.length;
        return { data: { packageVersions: { nodes: page, pageInfo: { hasNextPage: more, endCursor: more ? String(from + 50) : null } } } };
      }
      default:
        return { errors: [{ message: `attack-sim-sui: operation ${op} is not served` }] };
    }
  }

  return { name, view, graphql, log, count: (op) => log.filter((r) => r.op === op).length };
}

// =====================================================================================================================
// Personas: one hostile node per attack class
// =====================================================================================================================
export const suiPersona = Object.freeze({
  honest: (world, opts = {}) => createSuiNode({ view: world.canon, name: 'honest', ...opts }),
  /** A dead endpoint (every request is a transport failure). */
  down: (world) => createSuiNode({ view: world.canon, name: 'down', hooks: { request: () => { throw new SuiTransportDown(); } } }),
  /** SINGLE_PROVIDER / FORKED_HEAD: a consistent fork at the same height with forged objects and / or lineages. */
  forked: (world, { objects, lineages, depth = 1n, lead = 0n, referenceGasPrice = null, label = 'fork' } = {}) =>
    createSuiNode({ view: world.fork(label, { objects, lineages, depth, lead, referenceGasPrice }), name: 'forked' }),
  /** STALE_HEAD: an honest node stuck `behind` checkpoints back (its true old timestamp and state). */
  stale: (world, { behind = 40n } = {}) => createSuiNode({ view: world.canon, name: 'stale', hooks: { head: (v) => v.checkpoint(v.head - BigInt(behind)) } }),
  /** A node whose header claim is `lie(json, checkpoint)`; its object state is honest at its real head. */
  headerLiar: (world, { lie }) => createSuiNode({ view: world.canon, name: 'header-liar', hooks: { claim: (json, { checkpoint }) => lie(json, checkpoint) } }),
  /**
   * OLD_CANONICAL_REPLAY: presents the canonical checkpoint `back` checkpoints old (its own sequence number and digest)
   * under the CURRENT timestamp, and serves that old checkpoint's object state honestly.
   */
  replayer: (world, { back = 100n } = {}) => {
    const old = () => world.canon.checkpoint(world.canon.head - BigInt(back));
    return createSuiNode({
      view: world.canon, name: 'replayer',
      hooks: {
        claim: (json) => ({ ...json, sequenceNumber: Number(old().seq), digest: old().digest }),
        readAt: () => old(),
      },
    });
  },
  /**
   * REORG_BETWEEN_READS: the header read answers the honest head; the object read (a separate round trip) is served
   * from a sibling state of that checkpoint with `objects` forged.
   */
  skewed: (world, { objects } = {}) => {
    const sibling = world.fork('skew', { objects, depth: 1n });
    return createSuiNode({ view: world.canon, name: 'skewed', hooks: { readAt: ({ checkpoint }) => sibling.checkpoint(checkpoint.seq) } });
  },
  /** PIN_IGNORED: answers every object read at its own head, whatever checkpoint the key pins (`atCheckpoint`). */
  pinIgnorer: (world, opts = {}) => createSuiNode({ view: world.canon, name: 'pin-ignorer', ...opts, hooks: { ...opts.hooks, readAt: ({ head }) => head } }),
  /** BASE_FEE_SPOOF: the epoch's reference gas price is forged in every header and epoch answer. */
  gasPriceLiar: (world, { referenceGasPrice = '1' } = {}) => createSuiNode({
    view: world.canon, name: 'rgp-liar',
    hooks: { claim: (json) => ({ ...json, epoch: { ...json.epoch, referenceGasPrice: String(referenceGasPrice) } }), gasPrice: () => String(referenceGasPrice) },
  }),
  /** NULL_FIELD_COERCION / OMITTED_ROWS / LOOKALIKE lies on object rows: `edit(raw, { id })` rewrites a row (null = omit). */
  rowLiar: (world, { edit, name = 'row-liar' }) => createSuiNode({ view: world.canon, name, hooks: { row: (raw, ctx) => edit(raw, ctx) } }),
  /** LYING_ARMED_PROOF / OMITTED_ROWS on lineage: `edit(nodes, { address })` rewrites a packageVersions answer. */
  lineageLiar: (world, { edit, name = 'lineage-liar' }) => createSuiNode({ view: world.canon, name, hooks: { lineageOut: (nodes, ctx) => edit(nodes, ctx) } }),
});

// =====================================================================================================================
// fetch adapter (GraphQL over HTTP POST)
// =====================================================================================================================
const httpJson = (payload, status = 200) => ({ ok: status >= 200 && status < 300, status, headers: new Headers({ 'Content-Type': 'application/json' }), json: async () => payload, text: async () => JSON.stringify(payload) });

/**
 * A `fetch` over simulator nodes. `routes`: Map(url | host -> node) or (url) => node. Unknown URLs throw (a test never
 * reaches a real network). Counts requests per URL in `fetchImpl.requests`.
 */
export function suiFetch(routes) {
  const requests = new Map();
  const nodeFor = (url) => (typeof routes === 'function' ? routes(url) : routes.get(url) ?? routes.get(new URL(url).host) ?? null);
  const fetchImpl = async (url, init = {}) => {
    const node = nodeFor(String(url));
    if (!node) throw new Error(`attack-sim-sui: no node for ${new URL(String(url)).host} (a test must never reach a real network)`);
    requests.set(String(url), (requests.get(String(url)) ?? 0) + 1);
    const body = JSON.parse(init.body);
    try {
      return httpJson(JSON.parse(JSON.stringify(await node.graphql(body.query, body.variables ?? {}))));
    } catch (err) {
      if (err instanceof SuiTransportDown) return httpJson({}, 503);
      throw err;
    }
  };
  fetchImpl.requests = requests;
  return fetchImpl;
}
