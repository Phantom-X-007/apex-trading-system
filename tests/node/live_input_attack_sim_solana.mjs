/**
 * W69 live-input attack matrix: the Solana transport of the shared adversarial provider simulator (test helper, not a
 * test file). The attack classes, cell model and matrix runner are tests/node/live_input_attack_sim.mjs; this module adds
 * what the two Solana bots (sol_jito_bot, meme_jito_bot) read chain state through:
 *   - a slot-indexed world (`createSolanaWorld`): accounts are values or functions of the slot, so a read answered at the
 *     wrong slot shows; `world.fork(label, { edit })` is a consistent lie at the same slots;
 *   - one JSON-RPC node of it (`createSolanaNode`) answering only what the readers call (getSlot, getBlockHeight,
 *     getLatestBlockhash, isBlockhashValid, getRecentPrioritizationFees, getEpochInfo, getMultipleAccounts / getAccountInfo with
 *     context.slot and minContextSlot, getTokenLargestAccounts capped at 20 rows as on mainnet, getBlocks / getBlock over
 *     `world.ledger` as Agave answers them: `solanaBlockAnswer`);
 *   - personas (`solPersona`), one per attack class that applies on Solana, and the transports: `solanaFetch` (HTTP
 *     JSON-RPC, what ReadOnlyRpc / createSnapshotRpcClient / createSolanaReadOnlyRpcClient POST), `solanaProbe` (a bare
 *     `{ call }` client) and `jitoTipFloorFetch` (Jito's public tip-floor endpoint).
 * Imports nothing from the code under test. No network, no keys, no clock of its own.
 */
import { createHash } from "node:crypto";

export const TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA";
export const TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb";
/** Mainnet `getTokenLargestAccounts` returns at most this many rows. */
export const LARGEST_ACCOUNTS_CAP = 20;
/** A blockhash is valid for 150 blocks after its own. */
export const BLOCKHASH_VALIDITY = 150;

const ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
/** Base58 (Bitcoin alphabet), restated. */
export function b58(bytes) {
  const buf = Buffer.from(bytes);
  let n = BigInt(`0x${buf.toString("hex") || "0"}`);
  let out = "";
  while (n > 0n) {
    out = ALPHABET[Number(n % 58n)] + out;
    n /= 58n;
  }
  for (const b of buf) {
    if (b !== 0) break;
    out = `1${out}`;
  }
  return out;
}
/** Base58 decode (Bitcoin alphabet), restated. */
function b58Decode(text) {
  let n = 0n;
  for (const c of String(text)) {
    const i = ALPHABET.indexOf(c);
    if (i < 0) throw new RangeError("invalid base58");
    n = n * 58n + BigInt(i);
  }
  const out = [];
  while (n > 0n) {
    out.unshift(Number(n & 0xffn));
    n >>= 8n;
  }
  for (const c of String(text)) {
    if (c !== "1") break;
    out.unshift(0);
  }
  return Buffer.from(out);
}
/** A deterministic 32-byte key for a label. */
export const solKey = (label) => b58(createHash("sha256").update(`apex-attack-sim-sol|${label}`).digest());

export class SolRpcError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
    this.rpcError = true;
  }
}
export class SolTransportDown extends Error {
  constructor(message = "connection refused") {
    super(message);
    this.transport = true;
  }
}

const accountBytes = (a) => (Buffer.isBuffer(a.data) ? a.data : Array.isArray(a.data) ? Buffer.from(a.data[0], "base64") : Buffer.from(a.data ?? []));
/** The JSON an RPC node answers for one account (base64 encoding). */
export const accountJson = (a) => {
  if (!a) return null;
  const data = accountBytes(a);
  return { data: [data.toString("base64"), "base64"], executable: a.executable === true, lamports: a.lamports ?? 2_039_280, owner: a.owner, rentEpoch: 18_446_744_073_709_551_615n, space: data.length };
};

class SolView {
  constructor({ world, label, parent = null, accounts, head, feeAt, timeShiftMs = 0 }) {
    Object.assign(this, { world, label, parent, accounts, head, feeAt, timeShiftMs });
  }
  /** The account at `address` as of `slot` (accounts are values or (slot, view) => value). */
  account(address, slot = this.head) {
    const a = this.accounts.get(address);
    return typeof a === "function" ? a(slot, this) : a ?? null;
  }
  blockhash(slot) {
    return b58(createHash("sha256").update(`apex-attack-sim-sol|${this.label}|${slot}`).digest());
  }
  blockHeight(slot) {
    return slot - this.world.skipped;
  }
  /** Token accounts of `mint` at `slot`, largest first: { address, amount, decimals } (every row, uncapped). */
  tokenAccountsOf(mint, slot = this.head) {
    const mintAcc = this.account(mint, slot);
    const decimals = mintAcc ? accountBytes(mintAcc)[44] ?? 0 : 0;
    const rows = [];
    for (const address of this.accounts.keys()) {
      const a = this.account(address, slot);
      if (!a || (a.owner !== TOKEN_PROGRAM && a.owner !== TOKEN_2022_PROGRAM)) continue;
      const d = accountBytes(a);
      if (d.length < 165 || b58(d.subarray(0, 32)) !== mint) continue;
      rows.push({ address, amount: d.readBigUInt64LE(64), decimals });
    }
    return rows.sort((x, y) => (y.amount > x.amount ? 1 : y.amount < x.amount ? -1 : x.address < y.address ? -1 : 1));
  }
}

/**
 * createSolanaWorld({ headSlot, accounts, feeAt, skipped }) -> world
 *   world.canon                       the honest chain (a SolView); world.advance(k) moves its head
 *   world.fork(label, { edit, lead }) a consistent lie: a copy of the honest accounts edited by `edit(map)`, its own
 *                                     blockhashes, `lead` slots ahead of the honest head
 * `accounts`: Map(address -> account | (slot, view) => account | null); account = { owner, data (Buffer | [b64, "base64"]),
 * lamports? }. `feeAt(slot)` -> the prioritization fee (micro-lamports / CU) landed in that slot. `skipped`: slots minus
 * block height (Solana skips slots).
 */
export function createSolanaWorld({ headSlot, accounts = new Map(), feeAt = () => 10_000, skipped = 20_000_000 } = {}) {
  if (headSlot === undefined) throw new TypeError("createSolanaWorld needs headSlot");
  const world = { skipped };
  world.canon = new SolView({ world, label: "canon", accounts: new Map(accounts), head: Number(headSlot), feeAt });
  world.advance = (k = 1) => {
    world.canon.head += k;
    return world.canon.head;
  };
  world.fork = (label, { edit = null, lead = 0, feeAt: fee = null } = {}) => {
    const copy = new Map(world.canon.accounts);
    if (typeof edit === "function") edit(copy);
    return new SolView({ world, label, parent: world.canon, accounts: copy, head: world.canon.head + lead, feeAt: fee ?? world.canon.feeAt });
  };
  return world;
}

/**
 * createSolanaNode({ view, name, hooks }) -> node. An honest node of `view` unless a hook says otherwise. Hooks:
 *   request(method, params)          -> { result } | { error } to answer anything; throw SolTransportDown
 *   head(view)                       -> the slot this node treats as its tip (a lagging node)
 *   readAt({ method, params, n })    -> the slot (and optionally the view) a state read is answered at:
 *                                       a number, or { slot, view, contextSlot } (n = this node's nth state read)
 *   result(method, result, params)   -> rewrite any answer (null fields, lies about slots / fees / blockhashes);
 *                                       return undefined for "unchanged" (null is a real answer)
 *   largest(rows, mint)              -> rewrite getTokenLargestAccounts rows before the 20-row cap
 *   confirmedLag                     slots this node's confirmed fork trails the highest slot it has served
 *   blockReady(slot)                 false: that slot's transaction statuses are not written yet (getBlock -32014)
 *   ledger(slot)                     this node's own blocks instead of `world.ledger` (a node serving another chain)
 * State reads honour `minContextSlot` (error -32016, as mainnet) unless `readAt` says where they run.
 */
export function createSolanaNode({ view, name = "node", hooks = {} } = {}) {
  const log = [];
  let reads = 0;
  let served = 0; // the highest context slot this node has answered at: it holds a bank there
  const tip = () => (hooks.head ? hooks.head(view) : view.head);
  const ctx = (slot) => ({ apiVersion: "2.2.7", slot });
  function stateSlot(method, params, opts) {
    reads += 1;
    if (hooks.readAt) {
      const at = hooks.readAt({ method, params, n: reads });
      if (at !== undefined && at !== null) {
        const out = typeof at === "number" ? { slot: at, view, contextSlot: at } : { view, ...at, contextSlot: at.contextSlot ?? at.slot };
        served = Math.max(served, out.contextSlot);
        return out;
      }
    }
    const slot = tip();
    if (opts?.minContextSlot !== undefined && opts.minContextSlot > slot) throw new SolRpcError(-32016, "Minimum context slot has not been reached");
    served = Math.max(served, slot);
    return { slot, view, contextSlot: slot };
  }
  function answer(method, params) {
    switch (method) {
      case "getSlot":
        return tip();
      case "getBlockHeight":
        return view.blockHeight(tip());
      case "getLatestBlockhash": {
        const [opts] = params;
        const s = tip();
        if (opts?.minContextSlot !== undefined && opts.minContextSlot > s) throw new SolRpcError(-32016, "Minimum context slot has not been reached");
        return { context: ctx(s), value: { blockhash: view.blockhash(s), lastValidBlockHeight: view.blockHeight(s) + BLOCKHASH_VALIDITY } };
      }
      case "isBlockhashValid": {
        // true iff `blockhash` is one of this node's own last BLOCKHASH_VALIDITY blockhashes (a fork's are not the canon's)
        const [hash, opts] = params;
        const s = tip();
        if (opts?.minContextSlot !== undefined && opts.minContextSlot > s) throw new SolRpcError(-32016, "Minimum context slot has not been reached");
        let valid = false;
        for (let k = 0; k <= BLOCKHASH_VALIDITY && !valid; k++) valid = view.blockhash(s - k) === hash;
        return { context: ctx(s), value: valid };
      }
      case "getRecentPrioritizationFees": {
        const s = tip();
        return Array.from({ length: 20 }, (_, i) => ({ slot: s - 19 + i, prioritizationFee: view.feeAt(s - 19 + i) }));
      }
      case "getEpochInfo": {
        const s = tip();
        return { absoluteSlot: s, blockHeight: view.blockHeight(s), epoch: Math.floor(s / 432_000), slotIndex: s % 432_000, slotsInEpoch: 432_000, transactionCount: null };
      }
      case "getMultipleAccounts": {
        const [keys, opts] = params;
        const at = stateSlot(method, params, opts);
        return { context: ctx(at.contextSlot), value: keys.map((k) => accountJson(at.view.account(k, at.slot))) };
      }
      case "getAccountInfo": {
        const [k, opts] = params;
        const at = stateSlot(method, params, opts);
        return { context: ctx(at.contextSlot), value: accountJson(at.view.account(k, at.slot)) };
      }
      case "getTokenLargestAccounts": {
        const [mint, opts] = params;
        const at = stateSlot(method, params, opts);
        const mintAcc = at.view.account(mint, at.slot);
        if (!mintAcc || (mintAcc.owner !== TOKEN_PROGRAM && mintAcc.owner !== TOKEN_2022_PROGRAM)) throw new SolRpcError(-32602, "Invalid param: could not find mint");
        let rows = at.view.tokenAccountsOf(mint, at.slot);
        if (hooks.largest) rows = hooks.largest(rows, mint) ?? rows;
        return {
          context: ctx(at.contextSlot),
          value: rows.slice(0, LARGEST_ACCOUNTS_CAP).map((r) => ({ address: r.address, amount: r.amount.toString(), decimals: r.decimals, uiAmount: null, uiAmountString: r.amount.toString() })),
        };
      }
      case "getProgramAccounts": {
        const [programId, opts = {}] = params;
        const at = stateSlot(method, params, opts);
        const filters = Array.isArray(opts?.filters) ? opts.filters : [];
        let rows = [];
        for (const address of at.view.accounts.keys()) {
          const a = at.view.account(address, at.slot);
          if (!a || a.owner !== programId) continue;
          const d = accountBytes(a);
          const match = filters.every((f) => {
            if (f && typeof f.dataSize === "number") return d.length === f.dataSize;
            if (f && f.memcmp && typeof f.memcmp.offset === "number" && typeof f.memcmp.bytes === "string") {
              const needle = b58Decode(f.memcmp.bytes);
              return f.memcmp.offset + needle.length <= d.length && d.subarray(f.memcmp.offset, f.memcmp.offset + needle.length).equals(needle);
            }
            return true;
          });
          if (!match) continue;
          const sliced = opts?.dataSlice ? d.subarray(opts.dataSlice.offset, opts.dataSlice.offset + opts.dataSlice.length) : d;
          rows.push({ pubkey: address, account: accountJson({ ...a, data: sliced }) });
        }
        if (hooks.programAccounts) rows = hooks.programAccounts(rows, programId) ?? rows;
        return opts?.withContext ? { context: ctx(at.contextSlot), value: rows } : rows;
      }
      case "getBlocks":
      case "getBlock":
        return solanaBlockAnswer(method, params, {
          ledger: hooks.ledger ?? view.world.ledger, confirmed: Math.max(tip(), served) - (hooks.confirmedLag ?? 0), ready: hooks.blockReady, view,
        });
      default:
        throw new SolRpcError(-32601, `Method not found: ${method}`);
    }
  }
  async function rpc(method, params = []) {
    log.push({ method, params });
    if (hooks.request) {
      const over = await hooks.request(method, params);
      if (over !== undefined) {
        if (over.error) throw new SolRpcError(over.error.code ?? -32000, over.error.message ?? "error");
        return over.result;
      }
    }
    const out = answer(method, params);
    if (!hooks.result) return out;
    const lied = hooks.result(method, out, params);
    return lied === undefined ? out : lied; // a hook may answer null (a null field), so only undefined means "unchanged"
  }
  return { name, view, rpc, log, count: (m) => log.filter((r) => r.method === m).length };
}

/**
 * getBlocks / getBlock (commitment confirmed, transactionDetails "accounts") over `ledger(slot)` -> txs, or null for a
 * skipped slot (txs: [{ signature, err = null, accounts: [{ pubkey, writable, signer }] }]; no ledger: every slot produced,
 * empty), as Agave's rpc.rs answers them: getBlocks lists the produced slots of [start, min(end, confirmed)] (range cap
 * 500,000); getBlock of a slot above `confirmed`, or of an unrooted slot not on the confirmed fork, is -32004
 * BlockNotAvailable; of a skipped slot at or below the root (`confirmed` - 32) -32007 SlotSkipped; of a confirmed slot
 * whose statuses TransactionStatusService has not yet written (`ready(slot)` false) -32014 BlockStatusNotAvailableYet.
 */
export function solanaBlockAnswer(method, params, { ledger = () => [], confirmed, ready = () => true, view = null }) {
  const at = (slot) => ledger(slot) ?? null;
  if (method === "getBlocks") {
    const [start, end] = params;
    if (end - start > 500_000) throw new SolRpcError(-32602, "Invalid param: slot range too large; max 500000");
    const out = [];
    for (let s = start; s <= Math.min(end, confirmed); s++) if (at(s) !== null) out.push(s);
    return out;
  }
  const [slot] = params;
  const txs = slot <= confirmed ? at(slot) : null;
  if (txs === null) {
    if (slot <= confirmed - 32) throw new SolRpcError(-32007, `Slot ${slot} was skipped, or missing due to ledger jump to recent snapshot`);
    throw new SolRpcError(-32004, `Block not available for slot ${slot}`);
  }
  if (ready && !ready(slot)) throw new SolRpcError(-32014, `Block status not yet available for slot ${slot}`);
  const hash = (s) => b58(createHash("sha256").update(`apex-attack-sim-sol|block|${view?.label ?? "canon"}|${s}`).digest());
  let parent = slot - 1;
  while (parent > slot - 64 && at(parent) === null) parent--; // the previous produced slot
  return {
    blockHeight: view ? view.blockHeight(slot) : null, blockTime: null, blockhash: hash(slot), parentSlot: parent, previousBlockhash: hash(parent),
    transactions: txs.map((t) => ({
      transaction: { signatures: [t.signature], accountKeys: t.accounts.map((k) => ({ pubkey: k.pubkey, signer: k.signer === true, source: "transaction", writable: k.writable === true })) },
      meta: { err: t.err ?? null, status: t.err ? { Err: t.err } : { Ok: null }, fee: 5_000, preBalances: t.accounts.map(() => 0), postBalances: t.accounts.map(() => 0), preTokenBalances: [], postTokenBalances: [] },
      version: 0,
    })),
  };
}

// ---------------------------------------------------------------------------------------------------------------------
// Personas: one hostile node per attack class (parameters say what is forged)
// ---------------------------------------------------------------------------------------------------------------------
export const solPersona = Object.freeze({
  honest: (world) => createSolanaNode({ view: world.canon, name: "honest" }),
  down: (world) => createSolanaNode({ view: world.canon, name: "down", hooks: { request: () => { throw new SolTransportDown(); } } }),
  /** FORKED_HEAD / SINGLE_PROVIDER: a consistent fork at the same slots with forged accounts / fees. */
  forked: (world, { edit, lead = 0, feeAt = null, label = "fork" } = {}) => createSolanaNode({ view: world.fork(label, { edit, lead, feeAt }), name: "forked" }),
  /** STALE_HEAD: an honest node stuck `slotsBehind` slots back (its true old state, blockhash and fees). */
  stale: (world, { slotsBehind = 25 } = {}) => createSolanaNode({ view: world.canon, name: "stale", hooks: { head: (v) => v.head - slotsBehind } }),
  /**
   * PIN_IGNORED: state reads ignore minContextSlot and are answered `behind` slots back (with that true context slot,
   * or `claimSlot` when the node also lies about where it read).
   */
  pinIgnorer: (world, { behind = 3, claimSlot = null } = {}) =>
    createSolanaNode({ view: world.canon, name: "pin-ignorer", hooks: { readAt: () => ({ slot: world.canon.head - behind, contextSlot: claimSlot ?? world.canon.head - behind }) } }),
  /**
   * REORG_BETWEEN_READS: the node's `nth` state read (and every one after it) is answered from a different state: a fork
   * edited by `edit` (a reorg / a trade in between), `slotDelta` slots from the honest head.
   */
  slotSkew: (world, { nth = 2, edit = null, slotDelta = 0 } = {}) => {
    const after = edit ? world.fork("skew", { edit }) : world.canon;
    return createSolanaNode({ view: world.canon, name: "slot-skew", hooks: { readAt: ({ n }) => (n >= nth ? { slot: world.canon.head + slotDelta, view: after } : null) } });
  },
  /** UNATTESTED_READ: state answers without `context` (no slot they were read at). */
  unattested: (world) =>
    createSolanaNode({ view: world.canon, name: "unattested", hooks: { result: (m, out) => (out && typeof out === "object" && "context" in out ? { value: out.value } : out) } }),
  /** Any answer rewritten: `lie(method, result, params)` (null fields, slot / blockhash / fee lies). */
  liar: (world, { lie, name = "liar" } = {}) => createSolanaNode({ view: world.canon, name, hooks: { result: (m, out, p) => lie(m, out, p) } }),
  /** BASE_FEE_SPOOF: every recent prioritization fee answered as `fee`. */
  feeSpoofer: (world, { fee = 0 } = {}) =>
    createSolanaNode({ view: world.canon, name: "fee-spoofer", hooks: { result: (m, out) => (m === "getRecentPrioritizationFees" ? out.map((r) => ({ ...r, prioritizationFee: fee })) : out) } }),
  /** OLD_CANONICAL_REPLAY: getLatestBlockhash answers the canonical blockhash of the slot `back` slots old, under the current context slot. */
  blockhashReplayer: (world, { back = 200 } = {}) =>
    createSolanaNode({
      view: world.canon, name: "blockhash-replayer",
      hooks: { result: (m, out) => (m === "getLatestBlockhash" ? { context: out.context, value: { blockhash: world.canon.blockhash(world.canon.head - back), lastValidBlockHeight: world.canon.blockHeight(world.canon.head - back) + BLOCKHASH_VALIDITY } } : out) },
    }),
  /** OMITTED_ROWS: getTokenLargestAccounts drops the rows `drop(row)` selects. */
  holderOmitter: (world, { drop }) => createSolanaNode({ view: world.canon, name: "holder-omitter", hooks: { largest: (rows) => rows.filter((r) => !drop(r)) } }),
  /** OMITTED_ROWS: getProgramAccounts drops the rows `drop(row)` selects. */
  programAccountOmitter: (world, { drop }) => createSolanaNode({ view: world.canon, name: "gpa-omitter", hooks: { programAccounts: (rows) => rows.filter((r) => !drop(r)) } }),
});

// ---------------------------------------------------------------------------------------------------------------------
// Transports
// ---------------------------------------------------------------------------------------------------------------------
const jsonText = (payload) => JSON.stringify(payload, (_, v) => (typeof v === "bigint" ? v.toString() : v)).replace(/"rentEpoch":"(\d+)"/g, '"rentEpoch":$1');
const httpReply = (text, status = 200) => ({ ok: status >= 200 && status < 300, status, headers: new Headers({ "content-type": "application/json" }), text: async () => text, json: async () => JSON.parse(text) });

/**
 * A `fetch` over simulator nodes: `routes` = Map(url | host -> node) or (url) => node. Unknown URLs throw (a test never
 * reaches a real network). Batch bodies are answered in order. A transport-down node answers HTTP 503.
 */
export function solanaFetch(routes) {
  const requests = new Map();
  const nodeFor = (url) => (typeof routes === "function" ? routes(url) : routes.get(url) ?? routes.get(new URL(url).host) ?? null);
  const one = async (node, body) => {
    try {
      return { jsonrpc: "2.0", id: body.id, result: await node.rpc(body.method, body.params ?? []) };
    } catch (err) {
      if (err instanceof SolTransportDown) throw err;
      if (err instanceof SolRpcError) return { jsonrpc: "2.0", id: body.id, error: { code: err.code, message: err.message } };
      throw err;
    }
  };
  const fetchImpl = async (url, init = {}) => {
    const node = nodeFor(String(url));
    if (!node) throw new Error(`attack-sim: no Solana node for ${new URL(String(url)).host} (a test must never reach a real network)`);
    requests.set(String(url), (requests.get(String(url)) ?? 0) + 1);
    const body = JSON.parse(init.body);
    try {
      const payload = Array.isArray(body) ? await Promise.all(body.map((b) => one(node, b))) : await one(node, body);
      return httpReply(jsonText(payload));
    } catch (err) {
      if (err instanceof SolTransportDown) return httpReply("{}", 503);
      throw err;
    }
  };
  fetchImpl.requests = requests;
  return fetchImpl;
}

/** A bare read client over one node: `{ call(method, params) }` (what a reader sees after JSON, no BigInt). */
export function solanaProbe(node) {
  return {
    node,
    call: async (method, params = []) => {
      try {
        return JSON.parse(jsonText(await node.rpc(method, params) ?? null));
      } catch (err) {
        if (err instanceof SolRpcError) throw Object.assign(new Error(err.message), { code: err.code, rpcError: true });
        throw Object.assign(new Error(err.message), { transport: true });
      }
    },
  };
}

/**
 * Jito's public tip-floor endpoint (GET, JSON array of one percentile row in SOL). `rows` is the body array (or a function
 * of the request count); `status` an HTTP status. Raw number tokens are kept exactly as written (`raw` strings are inlined).
 */
export function jitoTipFloorFetch({ rows, status = 200, raw = null } = {}) {
  let n = 0;
  const fetchImpl = async (url, init = {}) => {
    n += 1;
    if (!/^https:\/\/[^/]*jito/.test(String(url))) throw new Error(`attack-sim: tip floor fetch to an unexpected host ${new URL(String(url)).host}`);
    if (init.method && init.method !== "GET") throw new Error("the tip floor is a GET endpoint");
    const body = raw ?? JSON.stringify(typeof rows === "function" ? rows(n) : rows);
    return { ok: status >= 200 && status < 300, status, headers: new Headers({ "content-type": "application/json" }), body: null, text: async () => body };
  };
  fetchImpl.count = () => n;
  return fetchImpl;
}

/** A landed-tips percentile row as Jito publishes it (SOL decimal literals). */
export const tipFloorRow = ({ p50 = "0.00001", p75 = "0.00005", p95 = "0.0002", time = "2026-12-07T00:00:00Z" } = {}) => ({
  time, landed_tips_25th_percentile: p50, landed_tips_50th_percentile: p50, landed_tips_75th_percentile: p75, landed_tips_95th_percentile: p95,
  landed_tips_99th_percentile: p95, ema_landed_tips_50th_percentile: p50,
});
