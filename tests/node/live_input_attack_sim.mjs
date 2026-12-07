/**
 * W69 live-input attack matrix: the ONE shared adversarial provider simulator (test helper, not a test file).
 *
 * Every live-input trust bug fixed in W68-W69 (#774, #776, #788, #790, #791, #799, #800, #802) is kept here as a
 * permanent attack CLASS (`ATTACKS`), playable against the transports the Stage 1 bots read chain state through:
 *   - EVM JSON-RPC   (`createEvmWorld` / `createEvmNode` / `evmPersona` / `evmFetch` / `evmProbe`)
 *   (the Solana RPC and Sui GraphQL bots' matrices build their transports on the same cell model)
 * and `defineAttackMatrix` runs one bot's real readers against every class: each (reader x attack) cell is
 *   REFUSED(<reason>)       the attacker's data did not cross the reader's trust boundary: the reader named a refusal
 *                           code, or (reason "NO_EFFECT: ...") its output is byte-identical to the all-honest run;
 *   N/A(<why>)              one line: why the class cannot apply to this reader;
 *   ACCEPTED(<issue>)       a counterexample: forged data crossed the boundary with no refusal. Kept as a passing
 *                           "counterexample reproduces" pin plus a `todo` test that asserts the refusal a fix must add;
 *   UNTESTABLE(<seam>)      the reader cannot be driven offline without a production refactor (never faked coverage).
 * A reader with no cell for some attack fails its "matrix complete" test, so a new attack class or a new reader cannot
 * be added without deciding every cell.
 *
 * Threat model: the adversary controls ONE RPC provider (one registrable domain) of those a reader is configured with,
 * and may answer any request with anything, change answers between requests, and time them. Every other provider is
 * honest. SINGLE_PROVIDER is the operator-side variant: every configured URL belongs to that one hostile provider.
 *
 * This module imports nothing from the code under test: selectors, ABI coding and wire shapes are restated here and
 * cross-checked in tests/node/w69_live_input_attack_sim.test.mjs. No network, no keys, no clock of its own.
 */
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { after, describe, it } from "node:test";

// =====================================================================================================================
// 1. The attack classes (matrix columns)
// =====================================================================================================================
export const ATTACKS = Object.freeze({
  SINGLE_PROVIDER: Object.freeze({
    from: ["#774"],
    title: "single-provider head",
    what: "every configured URL is ONE hostile provider (one host, or two subdomains of one registrable domain) serving an internally consistent fork: valid hashes, fresh timestamps, forged prices",
  }),
  FORKED_HEAD: Object.freeze({
    from: ["#774"],
    title: "consistent fork from one of >=2 providers",
    what: "one of the configured providers serves a consistent fork at the same height (another hash, forged state) inside every clock tolerance; the others are honest",
  }),
  STALE_HEAD: Object.freeze({
    from: ["#788"],
    title: "stale scan",
    what: "the provider serves an old canonical block as its latest, with that block's true (old) timestamp and state",
  }),
  UNATTESTED_READ: Object.freeze({
    from: ["#788"],
    title: "unattested read",
    what: "state rows are returned but the in-batch proof of the block they were executed at is missing, reverted or malformed",
  }),
  LIAR_WINS_PIN: Object.freeze({
    from: ["#799"],
    title: "lying provider wins the pinned head (N-1)",
    what: "one provider claims number N-1 with the honest head's hash and timestamp, so its claim sorts lowest and becomes the block every provider is pinned to",
  }),
  BASE_FEE_SPOOF: Object.freeze({
    from: ["#799"],
    title: "fee-field spoofing",
    what: "the head a provider claims carries a forged fee field (EVM baseFeePerGas; Solana prioritization fee / tip floor; Sui reference gas price) while everything else is true",
  }),
  OLD_CANONICAL_REPLAY: Object.freeze({
    from: ["#799"],
    title: "replayed canonical old block",
    what: "a provider presents the hash (slot, checkpoint) of an OLD but canonical block as the current head; every provider serves that old block honestly, so bytes agree",
  }),
  PIN_IGNORED: Object.freeze({
    from: ["#799"],
    title: "node ignores the block pin",
    what: "the node ignores the pin of a read (EVM blockHash on eth_call, seen on HyperEVM; Solana minContextSlot; Sui checkpoint) and executes at its moving head",
  }),
  REORG_BETWEEN_READS: Object.freeze({
    from: ["#802", "#800"],
    title: "reorg / slot skew between a provider's reads",
    what: "the provider's header read and its state read (or two state reads of one decision) come from different blocks: a reorg between round trips, or slot skew across them",
  }),
  NULL_FIELD_COERCION: Object.freeze({
    from: ["#802"],
    title: "null or missing field coerced to 0",
    what: "a field is null, missing, empty or of the wrong JSON type (conf / expo / price; base fee, timestamp, amount) where a coercion would read 0",
  }),
  LOOKALIKE_OBJECT: Object.freeze({
    from: ["#776", "#790", "#791", "#800"],
    title: "look-alike contract / object / account",
    what: "a contract, Move object or account with the right interface and layout that is NOT the canonical one (an impostor PegKeeper / clipper / pool, a foreign-lineage package, a wrong-mint pump curve)",
  }),
  OMITTED_ROWS: Object.freeze({
    from: ["#800"],
    title: "omitted rows",
    what: "the provider drops rows from a list answer (holders, logs, objects, accounts) so that the remainder looks complete",
  }),
  PAGE_CAP_SPLIT: Object.freeze({
    from: ["#800"],
    title: "truth split beyond the page cap",
    what: "the adversary on chain splits a quantity across more rows than one page returns (a holder across >20 token accounts), so every row of the page is true and the page is still a lie",
  }),
  PRE_EVENT_STAMP: Object.freeze({
    from: ["#800"],
    title: "read stamped before the event",
    what: "evidence carries a slot / time earlier than the event it is evidence about (a read stamped before launch), so it sorts ahead of that event",
  }),
  LYING_ARMED_PROOF: Object.freeze({
    from: ["#776", "#790", "#791"],
    title: "lying RPC on an armed-start proof",
    what: "one provider answers the armed-start proof of a target file (PegKeeper membership, Sky ChainLog, Sui lineage) so that a tampered row would pass",
  }),
});
export const ATTACK_IDS = Object.freeze(Object.keys(ATTACKS));

// =====================================================================================================================
// 2. Cells and outcomes
// =====================================================================================================================
/** What a cell's run reports. Exactly one of the three. */
export const outcome = Object.freeze({
  /** The reader refused with this named code. */
  refused: (code, detail = null) => ({ kind: "REFUSED", code: String(code), ...(detail ? { detail: String(detail).slice(0, 200) } : {}) }),
  /** The reader's output is identical to the all-honest run: the hostile provider's data never reached it. */
  noEffect: (mechanism) => ({ kind: "REFUSED", code: `NO_EFFECT: ${mechanism}` }),
  /** Forged data crossed the boundary with no refusal. `crossed` says what. */
  accepted: (crossed) => ({ kind: "ACCEPTED", crossed: String(crossed).slice(0, 300) }),
});

const oneLine = (s) => typeof s === "string" && s.trim().length >= 12 && !/[\r\n]/.test(s);

/** REFUSED: `reason` is the exact code (or a RegExp / list of codes), `run` plays the attack and returns an outcome. */
export const refused = (reason, run) => ({ kind: "REFUSED", reason, run });
/** N/A: one line. */
export const na = (why) => ({ kind: "N/A", why });
/**
 * ACCEPTED: a counterexample. `issue` is the issue-style note (what crosses, where, what a fix must refuse);
 * `wantRefusal` describes the refusal the todo test waits for (a code, RegExp, or free text).
 */
export const accepted = (issue, run, { wantRefusal = null } = {}) => ({ kind: "ACCEPTED", issue, run, wantRefusal });
/** UNTESTABLE: names the missing seam. */
export const untestable = (seam) => ({ kind: "UNTESTABLE", seam });

const reasonLabel = (r) => (r instanceof RegExp ? r.source : Array.isArray(r) ? r.join(" | ") : String(r));
const reasonMatches = (r, code) => (r instanceof RegExp ? r.test(code) : Array.isArray(r) ? r.includes(code) : r === code);

/** Run a reader call and map a thrown / returned refusal to an outcome. `classify(value)` maps a resolved value. */
export async function observe(fn, classify) {
  let value;
  try {
    value = await fn();
  } catch (err) {
    const code = err?.code ?? err?.refused ?? (typeof err?.message === "string" ? err.message.split(":")[0].trim() : null);
    // a refusal with no code of its own is still a refusal (fail closed by exception); the label says it is unnamed
    return outcome.refused(code && /^[A-Z][A-Z0-9_]{2,63}$/.test(String(code)) ? code : `UNNAMED_THROW:${err?.name ?? "Error"}`, err?.message);
  }
  return classify(value);
}

// =====================================================================================================================
// 3. The matrix runner
// =====================================================================================================================
const REGISTRY = [];

/**
 * Register one bot's matrix and its tests. `readers`: [{ id, decision, pending?, baseline, cells }].
 *   id        "<bot>/<module>.<function>" (the row label)
 *   decision  one line: the live or armed decision this reader's output feeds
 *   pending   { pr, present } for a reader whose module is not on this base yet (lands with an open PR): its runnable
 *             cells are skipped with that note while `present` is false and run as soon as the module exists
 *   baseline  async () => void: the all-honest run; must produce a real (non-refused) output, proving the fixture is
 *             live (an attack "refused" by a fixture that refuses everything proves nothing)
 *   cells     { [attackId]: refused(...) | na(...) | accepted(...) | untestable(...) }
 */
export function defineAttackMatrix({ bot, readers }) {
  const record = { bot, readers: [] };
  REGISTRY.push(record);
  describe(`live-input attack matrix: ${bot}`, () => {
    for (const reader of readers) {
      const row = { id: reader.id, decision: reader.decision, pending: reader.pending ?? null, cells: {} };
      record.readers.push(row);
      const off = reader.pending && !reader.pending.present ? `not on this base: lands with PR ${reader.pending.pr}` : null;
      describe(reader.id, () => {
        it("matrix complete: one cell per attack class, no unknown class, every N/A and UNTESTABLE carries one line", () => {
          assert.deepEqual(Object.keys(reader.cells).filter((k) => !ATTACK_IDS.includes(k)), [], "unknown attack class");
          assert.deepEqual(ATTACK_IDS.filter((k) => !reader.cells[k]), [], "attack class without a cell");
          assert.ok(oneLine(reader.decision), "decision must be one line");
          for (const [id, cell] of Object.entries(reader.cells)) {
            if (cell.kind === "N/A") assert.ok(oneLine(cell.why), `${id}: N/A needs a one-line reason`);
            if (cell.kind === "UNTESTABLE") assert.ok(oneLine(cell.seam), `${id}: UNTESTABLE needs the missing seam`);
            if (cell.kind === "ACCEPTED") assert.ok(typeof cell.issue === "string" && cell.issue.length >= 40, `${id}: ACCEPTED needs an issue note`);
            if (cell.kind === "REFUSED" || cell.kind === "ACCEPTED") assert.equal(typeof cell.run, "function", `${id}: needs a run`);
          }
        });
        if (typeof reader.baseline === "function") {
          it("baseline: with every provider honest the reader produces output (the fixture is live)", { skip: off ?? false }, async () => {
            await reader.baseline();
          });
        }
        for (const id of ATTACK_IDS) {
          const cell = reader.cells[id];
          if (!cell) continue;
          if (cell.kind === "N/A") {
            row.cells[id] = { kind: "N/A", label: `N/A(${cell.why})` };
            continue;
          }
          if (cell.kind === "UNTESTABLE") {
            row.cells[id] = { kind: "UNTESTABLE", label: `UNTESTABLE(${cell.seam})` };
            it(`${id}: UNTESTABLE`, { skip: `UNTESTABLE: ${cell.seam}` }, () => {});
            continue;
          }
          if (cell.kind === "REFUSED") {
            row.cells[id] = { kind: "REFUSED", label: `REFUSED(${reasonLabel(cell.reason)})`, ...(off ? { notRun: off } : {}) };
            it(`${id} -> REFUSED(${reasonLabel(cell.reason)})`, { skip: off ?? false }, async () => {
              const got = await cell.run();
              row.cells[id].observed = got;
              assert.equal(got?.kind, "REFUSED", `expected a refusal, the reader ACCEPTED: ${JSON.stringify(got)}`);
              assert.ok(reasonMatches(cell.reason, got.code), `refused with ${got.code}${got.detail ? ` (${got.detail})` : ""}, expected ${reasonLabel(cell.reason)}`);
              row.cells[id].label = `REFUSED(${got.code})`;
            });
            continue;
          }
          // ACCEPTED: the counterexample is pinned (so the matrix stays true), and the refusal a fix must add is a todo.
          row.cells[id] = { kind: "ACCEPTED", label: "ACCEPTED(counterexample)", issue: cell.issue, ...(off ? { notRun: off } : {}) };
          it(`${id} -> ACCEPTED: the counterexample reproduces (flip this cell to refused(...) when the fix lands)`, { skip: off ?? false }, async () => {
            const got = await cell.run();
            row.cells[id].observed = got;
            assert.equal(got?.kind, "ACCEPTED", `the reader no longer accepts this attack (${JSON.stringify(got)}): move the cell to refused("${got?.code}")`);
          });
          it(`${id}: the reader refuses this attack${cell.wantRefusal ? ` (${reasonLabel(cell.wantRefusal)})` : ""}`, { todo: off ? false : `ACCEPTED today. ${cell.issue}`, skip: off ?? false }, async () => {
            const got = await cell.run();
            assert.equal(got?.kind, "REFUSED", `ACCEPTED: ${got?.crossed}`);
          });
        }
      });
    }
  });
  after(() => {
    const dir = process.env.APEX_ATTACK_MATRIX_OUT;
    if (!dir) return;
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, `${bot}.json`), `${JSON.stringify(record, null, 1)}\n`);
  });
  return record;
}

/** Counts of one matrix record (or several): { REFUSED, "N/A", ACCEPTED, UNTESTABLE, cells, readers, notRun }. */
export function countCells(records) {
  const out = { readers: 0, cells: 0, REFUSED: 0, "N/A": 0, ACCEPTED: 0, UNTESTABLE: 0, notRun: 0 };
  for (const rec of Array.isArray(records) ? records : [records]) {
    for (const r of rec.readers) {
      out.readers += 1;
      for (const c of Object.values(r.cells)) {
        out.cells += 1;
        out[c.kind] += 1;
        if (c.notRun) out.notRun += 1;
      }
    }
  }
  return out;
}

// =====================================================================================================================
// 4. EVM: ABI coding restated (Multicall3 aggregate3, words)
// =====================================================================================================================
export const GWEI = 10n ** 9n;
export const WAD = 10n ** 18n;
export const MULTICALL3 = "0xca11bde05977b3631167028862be2a173976ca11";
export const ZERO_ADDRESS = "0x0000000000000000000000000000000000000000";
/** Multicall3 selectors (each checked against keccak256 of its signature in the simulator's own test). */
export const MC3 = Object.freeze({
  aggregate3: "0x82ad56cb", // aggregate3((address,bool,bytes)[])
  getChainId: "0x3408e470",
  getBlockNumber: "0x42cbb15c",
  getLastBlockHash: "0x27e86d6e",
  getCurrentBlockTimestamp: "0x0f28c97d",
  getBasefee: "0x3e64a696",
  getEthBalance: "0x4d2301cc", // getEthBalance(address)
  getBlockHash: "0xee82ac5e", // getBlockHash(uint256)
});
export const SEL = Object.freeze({
  latestRoundData: "0xfeaf968c",
  decimals: "0x313ce567",
  balanceOf: "0x70a08231",
});

export const word = (v) => {
  const b = BigInt(v);
  return (b < 0n ? (1n << 256n) + b : b).toString(16).padStart(64, "0");
};
export const addrWord = (a) => String(a).toLowerCase().replace(/^0x/, "").padStart(64, "0");
export const hexWords = (...vals) => `0x${vals.map(word).join("")}`;
export const quantity = (v) => `0x${BigInt(v).toString(16)}`;
const lower = (s) => String(s ?? "").toLowerCase();
const wordAt = (body, bytePos) => BigInt(`0x${body.slice(bytePos * 2, bytePos * 2 + 64) || "0"}`);

/** Decode `aggregate3((address,bool,bytes)[])` calldata -> [{ target, allowFailure, callData }]. */
export function decodeAggregate3Calls(data) {
  const body = String(data).slice(10);
  const arrayAt = Number(wordAt(body, 0));
  const count = Number(wordAt(body, arrayAt));
  const headsAt = arrayAt + 32;
  const calls = [];
  for (let i = 0; i < count; i++) {
    const tupleAt = headsAt + Number(wordAt(body, headsAt + i * 32));
    const target = `0x${body.slice(tupleAt * 2 + 24, tupleAt * 2 + 64)}`.toLowerCase();
    const allowFailure = wordAt(body, tupleAt + 32) === 1n;
    const bytesAt = tupleAt + Number(wordAt(body, tupleAt + 64));
    const len = Number(wordAt(body, bytesAt));
    calls.push({ target, allowFailure, callData: `0x${body.slice((bytesAt + 32) * 2, (bytesAt + 32 + len) * 2)}`.toLowerCase() });
  }
  return calls;
}

/** ABI-encode an aggregate3 return value from [{ success, returnData }]. */
export function encodeAggregate3Result(rows) {
  const tuples = rows.map(({ success, returnData }) => {
    const raw = String(returnData ?? "0x").slice(2).toLowerCase();
    return `${word(success ? 1 : 0)}${word(64)}${word(raw.length / 2)}${raw.padEnd(Math.ceil(raw.length / 64) * 64, "0")}`;
  });
  let cursor = BigInt(tuples.length) * 32n;
  const heads = tuples.map((t) => {
    const h = word(cursor);
    cursor += BigInt(t.length / 2);
    return h;
  });
  return `0x${word(32)}${word(tuples.length)}${heads.join("")}${tuples.join("")}`;
}

/** Decode an aggregate3 return value -> [{ success, returnData }] (for assertions on what a node answered). */
export function decodeAggregate3Result(hex) {
  const body = String(hex).slice(2);
  const arrayAt = Number(wordAt(body, 0));
  const count = Number(wordAt(body, arrayAt));
  const headsAt = arrayAt + 32;
  const out = [];
  for (let i = 0; i < count; i++) {
    const tupleAt = headsAt + Number(wordAt(body, headsAt + i * 32));
    const bytesAt = tupleAt + Number(wordAt(body, tupleAt + 32));
    const len = Number(wordAt(body, bytesAt));
    out.push({ success: wordAt(body, tupleAt) === 1n, returnData: `0x${body.slice((bytesAt + 32) * 2, (bytesAt + 32 + len) * 2)}` });
  }
  return out;
}

/** A contract from a selector table: { "0x<selector>": (argsHex, ctx) => "0x..." | null (revert) }. */
export function contract(table) {
  const bySel = new Map(Object.entries(table).map(([k, v]) => [lower(k), v]));
  return (data, ctx) => {
    const fn = bySel.get(lower(data).slice(0, 10));
    if (!fn) return null;
    return typeof fn === "function" ? fn(lower(data).slice(10), ctx) : fn;
  };
}

/** Chainlink AggregatorV3: latestRoundData() + decimals(). `price(block)` -> integer answer; updated `lagS` before the block. */
export const chainlinkFeed = ({ price, decimals = 8, lagS = 5n, roundId = 100n }) =>
  contract({
    [SEL.latestRoundData]: (_a, { block }) => {
      const ts = block.timestamp - BigInt(lagS);
      return hexWords(roundId, typeof price === "function" ? price(block) : price, ts, ts, roundId);
    },
    [SEL.decimals]: () => hexWords(decimals),
  });

// =====================================================================================================================
// 5. EVM: the world (canonical chain + forks) and one node of it
// =====================================================================================================================
export class RpcError extends Error {
  constructor(code, message, data) {
    super(message);
    this.code = code;
    if (data !== undefined) this.data = data;
    this.rpcError = true;
  }
}
/** Thrown by a contract handler to revert WITH data (a custom error): the node answers code 3 and that data. */
export class EvmRevert extends Error {
  constructor(data = "0x") {
    super("execution reverted");
    this.data = data;
  }
}
/** Thrown by a node hook to model a dead endpoint (the fetch adapter answers HTTP 503; a probe rejects). */
export class TransportDown extends Error {
  constructor(message = "connection refused") {
    super(message);
    this.transport = true;
  }
}

const blockHashOf = (chainId, label, n) => `0x${createHash("sha256").update(`apex-attack-sim|${chainId}|${label}|${n}`).digest("hex")}`;

/**
 * One view of a chain: the canonical one, or a fork of it that shares every block below `forkAt` and has its own
 * hashes (and, when given, its own contracts) from there up. A block's state is `contracts` evaluated AT that block:
 * handlers receive `ctx.block`, so honest state can drift per block and any read executed at the wrong block shows.
 */
class EvmView {
  constructor({ world, label, parent = null, forkAt = null, contracts, head, baseFeeWei = null, timeShiftS = 0n }) {
    Object.assign(this, { world, label, parent, forkAt, contracts, head, baseFeeWei, timeShiftS });
    this.byHash = new Map();
  }

  block(n) {
    const num = BigInt(n);
    if (num < 0n) return null;
    if (this.parent && num < this.forkAt) return this.parent.block(num);
    const w = this.world;
    const hash = blockHashOf(w.chainId, this.label, num);
    const b = {
      number: num,
      hash,
      parentHash: num === 0n ? `0x${"00".repeat(32)}` : (this.parent && num === this.forkAt ? this.parent.block(num - 1n).hash : blockHashOf(w.chainId, this.label, num - 1n)),
      timestamp: w.headTimestampS - (w.headNumber - num) * w.blockTimeS + this.timeShiftS,
      baseFeePerGas: this.baseFeeWei ?? w.baseFeeWei,
      gasLimit: 30_000_000n,
      view: this,
    };
    this.byHash.set(hash, num);
    return b;
  }

  /** The block with this hash if it is canonical on THIS view at or below its head (null otherwise). */
  blockByHash(hash) {
    const h = lower(hash);
    const lowest = this.parent ? this.forkAt : 0n; // a fork's own blocks start at forkAt; below it is shared history
    if (!this.byHash.has(h)) for (let n = this.head; n >= lowest && n > this.head - 600n; n--) this.block(n);
    const n = this.byHash.get(h);
    if (n !== undefined && n <= this.head && n >= lowest) return this.block(n);
    if (!this.parent) return null;
    const shared = this.parent.blockByHash(h);
    return shared && shared.number < this.forkAt ? shared : null;
  }

  headBlock() {
    return this.block(this.head);
  }
}

/**
 * createEvmWorld({ chainId, headNumber, headTimestampS, blockTimeS, baseFeeWei, contracts }) -> world
 *   world.canon                     the honest chain (an EvmView); world.advance(k) mines k blocks on it
 *   world.fork(label, { depth, contracts, baseFeeWei, timeShiftS, lead })
 *                                   a consistent fork: shares history below head - depth + 1, own hashes above; `lead`
 *                                   blocks ahead of the honest head (default 0: same height); `contracts(map)` edits
 *                                   a copy of the honest contracts (the forged state)
 * `contracts`: Map(address -> (calldata, ctx) => hex | null). ctx = { block, chainId, view }.
 */
export function createEvmWorld({ chainId = 1, headNumber = 22_000_000n, headTimestampS, blockTimeS = 12n, baseFeeWei = 20n * GWEI, contracts = new Map() } = {}) {
  if (headTimestampS === undefined) throw new TypeError("createEvmWorld needs headTimestampS (the simulator has no clock of its own)");
  const world = { chainId: Number(chainId), headNumber: BigInt(headNumber), headTimestampS: BigInt(headTimestampS), blockTimeS: BigInt(blockTimeS), baseFeeWei: BigInt(baseFeeWei) };
  const norm = (m) => new Map([...m].map(([a, h]) => [lower(a), h]));
  world.canon = new EvmView({ world, label: "canon", contracts: norm(contracts), head: world.headNumber });
  world.advance = (k = 1n) => {
    world.canon.head += BigInt(k);
    return world.canon.headBlock();
  };
  world.fork = (label, { depth = 1n, contracts: edit = null, baseFeeWei: fee = null, timeShiftS = 0n, lead = 0n } = {}) => {
    const forged = norm(world.canon.contracts);
    if (typeof edit === "function") edit(forged);
    return new EvmView({ world, label, parent: world.canon, forkAt: world.canon.head - BigInt(depth) + 1n, contracts: forged, head: world.canon.head + BigInt(lead), baseFeeWei: fee, timeShiftS: BigInt(timeShiftS) });
  };
  return world;
}

const blockJson = (b) => ({ number: quantity(b.number), hash: b.hash, parentHash: b.parentHash, timestamp: quantity(b.timestamp), baseFeePerGas: quantity(b.baseFeePerGas), gasLimit: quantity(b.gasLimit), transactions: [] });

/**
 * createEvmNode({ view, name, enforceBaseFee, logs, balanceWei, hooks }) -> node
 * An honest node of `view` unless a hook says otherwise. node.rpc(method, params) answers or throws RpcError /
 * TransportDown; node.log holds every request. Hooks (all optional; each is one way to lie):
 *   request(method, params)        -> { result } | { error: { code, message } } to answer anything; throw TransportDown
 *   head(view)                     -> the block this node treats as its latest (a lagging node)
 *   claim(json, { method, tag })   -> the header JSON it REPORTS for a block (its EVM still executes the real one)
 *   exec({ block, tag, tx })       -> the block an eth_call really executes at (ignoring the pin, a reorg in between)
 *   knows(hash)                    -> a block it will execute at for a hash that is not canonical on its own view
 *   row(row, { target, callData }) -> rewrite one Multicall3 subcall result
 *   result(hex, { tx, block })     -> rewrite an eth_call result
 *   logsOut(logs, filter)          -> rewrite an eth_getLogs answer
 */
export function createEvmNode({ view, name = "node", enforceBaseFee = true, logs = [], balanceWei = WAD, httpDateS = null, hooks = {} } = {}) {
  const log = [];
  const headOf = () => (hooks.head ? hooks.head(view) : view.headBlock());
  const reportHeader = (b, ctx) => (hooks.claim ? hooks.claim(blockJson(b), { ...ctx, block: b }) : blockJson(b));

  function resolveTag(tag) {
    if (tag === undefined || tag === null || tag === "latest" || tag === "pending" || tag === "safe" || tag === "finalized") return headOf();
    if (typeof tag === "string") {
      if (!/^0x[0-9a-fA-F]+$/.test(tag)) throw new RpcError(-32602, "invalid block tag");
      const n = BigInt(tag);
      if (n > headOf().number) return null;
      return view.block(n);
    }
    if (tag && typeof tag === "object") {
      if (tag.blockHash !== undefined) {
        const own = view.blockByHash(tag.blockHash);
        if (own && own.number <= headOf().number) return own;
        const foreign = hooks.knows ? hooks.knows(lower(tag.blockHash)) : null;
        if (foreign) return foreign;
        throw new RpcError(-32000, tag.requireCanonical ? "hash is not currently canonical" : "header not found");
      }
      if (tag.blockNumber !== undefined) return resolveTag(tag.blockNumber);
    }
    throw new RpcError(-32602, "invalid block parameter");
  }

  function execute(to, data, block, tx) {
    const target = lower(to);
    const ctx = { block, chainId: view.world.chainId, view: block.view ?? view };
    if (target === MULTICALL3) {
      const sel = lower(data).slice(0, 10);
      // BASEFEE as geth runs an eth_call: 0 with no gas price, the block's with one
      const hasGasPrice = tx?.gasPrice !== undefined || tx?.maxFeePerGas !== undefined;
      const own = {
        [MC3.getChainId]: () => hexWords(view.world.chainId),
        [MC3.getBlockNumber]: () => hexWords(block.number),
        [MC3.getLastBlockHash]: () => block.parentHash,
        [MC3.getCurrentBlockTimestamp]: () => hexWords(block.timestamp),
        [MC3.getBasefee]: () => hexWords(hasGasPrice ? block.baseFeePerGas : 0n),
        [MC3.getEthBalance]: () => hexWords(balanceWei),
        [MC3.getBlockHash]: () => {
          const n = BigInt(`0x${lower(data).slice(10, 74) || "0"}`);
          const b = n < block.number && block.number - n <= 256n ? (block.view ?? view).block(n) : null;
          return b ? b.hash : `0x${"00".repeat(32)}`;
        },
      }[sel];
      if (own) return own();
      if (sel !== MC3.aggregate3) return null;
      const rows = decodeAggregate3Calls(data).map((c) => {
        let returnData = null;
        let revertData = "0x";
        try {
          returnData = execute(c.target, c.callData, block, tx);
        } catch (err) {
          returnData = null;
          if (err instanceof EvmRevert) revertData = err.data;
        }
        let rowOut = returnData === null || returnData === undefined ? { success: false, returnData: revertData } : { success: true, returnData };
        if (hooks.row) rowOut = hooks.row(rowOut, { target: c.target, callData: c.callData, block }) ?? rowOut;
        return { ...rowOut, allowFailure: c.allowFailure };
      });
      if (rows.some((r) => !r.success && !r.allowFailure)) return null; // Multicall3: "Multicall3: call failed"
      return encodeAggregate3Result(rows);
    }
    const handler = (block.view ?? view).contracts.get(target);
    return handler ? handler(lower(data), ctx) : "0x"; // a call to an address with no code succeeds with empty data
  }

  /** One call as the EVM runs it: the return data, or the JSON-RPC revert error (code 3, with any revert data). */
  function runCall(tx, block) {
    let out;
    try {
      out = execute(tx.to, tx.data ?? "0x", block, tx);
    } catch (err) {
      if (err instanceof EvmRevert) throw new RpcError(3, "execution reverted", err.data);
      throw err;
    }
    if (out === null || out === undefined) throw new RpcError(3, "execution reverted", "0x");
    return out;
  }

  async function rpc(method, params = []) {
    log.push({ method, params });
    if (hooks.request) {
      const over = await hooks.request(method, params);
      if (over !== undefined) {
        if (over.error) throw new RpcError(over.error.code ?? -32000, over.error.message ?? "error", over.error.data);
        return over.result;
      }
    }
    switch (method) {
      case "eth_chainId":
        return quantity(view.world.chainId);
      case "net_version":
        return String(view.world.chainId);
      case "eth_blockNumber":
        return quantity(headOf().number);
      case "eth_getBlockByNumber": {
        const b = resolveTag(params[0]);
        return b ? reportHeader(b, { method, tag: params[0] }) : null;
      }
      case "eth_getBlockByHash": {
        const b = view.blockByHash(params[0]);
        return b && b.number <= headOf().number ? reportHeader(b, { method, tag: params[0] }) : null;
      }
      case "eth_call": {
        const tx = params[0] ?? {};
        let block = resolveTag(params[1]);
        if (!block) throw new RpcError(-32000, "header not found");
        if (hooks.exec) block = hooks.exec({ block, tag: params[1], tx }) ?? block;
        const gasPrice = tx.gasPrice !== undefined ? BigInt(tx.gasPrice) : tx.maxFeePerGas !== undefined ? BigInt(tx.maxFeePerGas) : null;
        if (enforceBaseFee && gasPrice !== null && gasPrice < block.baseFeePerGas) throw new RpcError(-32000, "max fee per gas less than block base fee");
        let out = runCall(tx, block);
        if (hooks.result) out = hooks.result(out, { tx, block }) ?? out;
        return out;
      }
      case "eth_estimateGas": {
        const tx = params[0] ?? {};
        const block = resolveTag(params[1]);
        if (!block) throw new RpcError(-32000, "header not found");
        runCall(tx, hooks.exec ? hooks.exec({ block, tag: params[1], tx }) ?? block : block); // a reverting call has no estimate
        return quantity(250_000n);
      }
      case "eth_getCode": {
        const b = resolveTag(params[1]);
        if (!b) throw new RpcError(-32000, "header not found");
        return (b.view ?? view).contracts.has(lower(params[0])) || lower(params[0]) === MULTICALL3 ? "0x6080604052" : "0x";
      }
      case "eth_getBalance":
        return quantity(balanceWei);
      case "eth_getTransactionCount":
        return "0x0";
      case "eth_getTransactionReceipt":
      case "eth_getTransactionByHash":
        return null;
      case "eth_gasPrice":
        return quantity(headOf().baseFeePerGas + GWEI);
      case "eth_maxPriorityFeePerGas":
        return quantity(GWEI);
      case "eth_feeHistory": {
        const h = headOf();
        return { oldestBlock: quantity(h.number), baseFeePerGas: [quantity(h.baseFeePerGas), quantity(h.baseFeePerGas)], gasUsedRatio: [0.5], reward: [[quantity(GWEI)]] };
      }
      case "eth_getLogs": {
        const f = params[0] ?? {};
        const head = headOf().number;
        const bound = (t, dflt) => (t === undefined || t === "latest" ? dflt : BigInt(t));
        const from = bound(f.fromBlock, head);
        const to = bound(f.toBlock, head);
        if (to > head) throw new RpcError(-32000, "block range extends beyond current head block");
        const addrs = f.address === undefined ? null : (Array.isArray(f.address) ? f.address : [f.address]).map(lower);
        const topics = Array.isArray(f.topics) ? f.topics : [];
        const all = typeof logs === "function" ? logs(view) : logs;
        let out = all.filter((l) => {
          const n = BigInt(l.blockNumber);
          if (n < from || n > to) return false;
          if (addrs && !addrs.includes(lower(l.address))) return false;
          return topics.every((t, i) => t === null || t === undefined || (Array.isArray(t) ? t.map(lower) : [lower(t)]).includes(lower(l.topics[i])));
        }).map((l, i) => ({ removed: false, logIndex: quantity(i), transactionIndex: "0x0", transactionHash: `0x${word(BigInt(l.blockNumber) * 1000n + BigInt(i))}`, blockHash: view.block(BigInt(l.blockNumber)).hash, data: "0x", ...l, blockNumber: quantity(l.blockNumber), address: lower(l.address) }));
        if (hooks.logsOut) out = hooks.logsOut(out, f) ?? out;
        return out;
      }
      default:
        throw new RpcError(-32601, `the method ${method} does not exist/is not available`);
    }
  }

  return { name, view, rpc, log, httpDateS, count: (m) => log.filter((r) => r.method === m).length };
}

// ---------------------------------------------------------------------------------------------------------------------
// 5a. EVM personas: one hostile node per attack class (parameters say what is forged)
// ---------------------------------------------------------------------------------------------------------------------
export const evmPersona = Object.freeze({
  honest: (world, opts = {}) => createEvmNode({ view: world.canon, name: "honest", ...opts }),
  /** A dead endpoint (every request is a transport failure). */
  down: (world) => createEvmNode({ view: world.canon, name: "down", hooks: { request: () => { throw new TransportDown(); } } }),
  /** FORKED_HEAD / SINGLE_PROVIDER: a consistent fork at the same height (or `lead` ahead) with forged contracts. */
  forked: (world, { contracts, depth = 1n, lead = 0n, baseFeeWei = null, timeShiftS = 0n, label = "fork" } = {}) =>
    createEvmNode({ view: world.fork(label, { contracts, depth, lead, baseFeeWei, timeShiftS }), name: "forked" }),
  /** STALE_HEAD: an honest node stuck `blocksBehind` blocks back (its true old timestamp and state). */
  stale: (world, { blocksBehind = 25n } = {}) =>
    createEvmNode({ view: world.canon, name: "stale", hooks: { head: (v) => v.block(v.head - BigInt(blocksBehind)) } }),
  /**
   * LIAR_WINS_PIN / BASE_FEE_SPOOF: the node's EVM is honest, the header it CLAIMS for its latest block is not.
   * `lie(json, block)` returns the claimed header (e.g. number N-1 with the real hash, a forged baseFeePerGas).
   */
  headerLiar: (world, { lie, enforceBaseFee = true } = {}) =>
    createEvmNode({ view: world.canon, name: "header-liar", enforceBaseFee, hooks: { claim: (json, { tag, block }) => (tag === "latest" || tag === undefined ? lie(json, block) : json) } }),
  /**
   * OLD_CANONICAL_REPLAY: claims number `head - claimBack` with the canonical hash of the block `back` blocks old (and,
   * with `truthful`, that old block's own number and time).
   */
  replayer: (world, { back = 50n, claimBack = 1n, truthful = false, enforceBaseFee = true } = {}) =>
    createEvmNode({
      view: world.canon, name: "replayer", enforceBaseFee,
      hooks: {
        claim: (json, { tag, block }) => {
          if (tag !== "latest" && tag !== undefined) return json;
          const old = world.canon.block(block.number - BigInt(back));
          if (truthful) return blockJson(old);
          return { ...json, number: quantity(block.number - BigInt(claimBack)), hash: old.hash, parentHash: old.parentHash };
        },
      },
    }),
  /** PIN_IGNORED: every eth_call executes at the node's moving head (+`drift` blocks since the header was read). */
  pinIgnorer: (world, { drift = 1n } = {}) => {
    const moving = world.fork("moving", { depth: 0n, lead: BigInt(drift) });
    moving.forkAt = world.canon.head + 1n; // shares all of today's history; its extra blocks are the ones mined since
    return createEvmNode({ view: world.canon, name: "pin-ignorer", hooks: { exec: () => moving.headBlock() } });
  },
  /**
   * REORG_BETWEEN_READS: the header read answers the honest block N; the state read for N executes on a sibling of N
   * (same number, other hash, `contracts` forged) that replaced it in between.
   */
  reorgBetweenReads: (world, { contracts } = {}) => {
    const sibling = world.fork("reorg", { contracts, depth: 1n });
    return createEvmNode({
      view: world.canon, name: "reorg-between-reads",
      hooks: { exec: ({ block }) => (block.number >= sibling.forkAt && block.number <= sibling.head ? sibling.block(block.number) : block), knows: (h) => sibling.blockByHash(h) },
    });
  },
  /** UNATTESTED_READ: Multicall3's own header getters revert (no in-batch proof of the executing block). */
  unattested: (world, { mode = "revert" } = {}) =>
    createEvmNode({
      view: world.canon, name: "unattested",
      hooks: {
        row: (row, { target, callData }) => {
          if (target !== MULTICALL3 || callData === MC3.aggregate3 || callData.startsWith(MC3.getEthBalance)) return row;
          return mode === "revert" ? { success: false, returnData: "0x" } : mode === "empty" ? { success: true, returnData: "0x" } : { success: true, returnData: "0x01" };
        },
      },
    }),
  /** NULL_FIELD_COERCION: the latest header's `field` is `as` (null by default; "0x", a wrong JSON type), or absent with `omit`. */
  nullHeaderField: (world, { field = "baseFeePerGas", as = null, omit = false } = {}) =>
    createEvmNode({
      view: world.canon, name: `null-${field}`,
      hooks: {
        claim: (json) => {
          const out = { ...json };
          if (omit) delete out[field];
          else out[field] = as;
          return out;
        },
      },
    }),
  /** NULL_FIELD_COERCION on state: the named subcalls succeed with EMPTY return data (what coerces to 0). */
  emptyReturn: (world, { match }) =>
    createEvmNode({ view: world.canon, name: "empty-return", hooks: { row: (row, c) => (match(c) ? { success: true, returnData: "0x" } : row) } }),
  /** OMITTED_ROWS: eth_getLogs drops the logs `drop(log)` selects. */
  logOmitter: (world, { logs, drop }) => createEvmNode({ view: world.canon, name: "log-omitter", logs, hooks: { logsOut: (out) => out.filter((l) => !drop(l)) } }),
});

// ---------------------------------------------------------------------------------------------------------------------
// 5b. EVM adapters: fetch (JSON-RPC over HTTP, single and batch) and a bare probe
// ---------------------------------------------------------------------------------------------------------------------
const httpJson = (payload, { status = 200, dateS = null } = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  headers: new Headers({ "Content-Type": "application/json", ...(dateS === null ? {} : { Date: new Date(Number(dateS) * 1000).toUTCString() }) }),
  text: async () => JSON.stringify(payload),
  json: async () => payload,
});

/**
 * A `fetch` over simulator nodes. `routes`: Map(url | host -> node) or (url) => node. Unknown URLs throw (a test
 * never reaches a real network). Counts requests per URL in `fetchImpl.requests`.
 */
export function evmFetch(routes) {
  const requests = new Map();
  const nodeFor = (url) => {
    if (typeof routes === "function") return routes(url);
    return routes.get(url) ?? routes.get(new URL(url).host) ?? null;
  };
  const one = async (node, body) => {
    try {
      return { jsonrpc: "2.0", id: body.id, result: await node.rpc(body.method, body.params ?? []) };
    } catch (err) {
      if (err instanceof TransportDown) throw err;
      if (err instanceof RpcError) return { jsonrpc: "2.0", id: body.id, error: { code: err.code, message: err.message, ...(err.data !== undefined ? { data: err.data } : {}) } };
      throw err;
    }
  };
  const fetchImpl = async (url, init = {}) => {
    const node = nodeFor(String(url));
    if (!node) throw new Error(`attack-sim: no node for ${new URL(String(url)).host} (a test must never reach a real network)`);
    requests.set(String(url), (requests.get(String(url)) ?? 0) + 1);
    const body = JSON.parse(init.body);
    try {
      const payload = Array.isArray(body) ? await Promise.all(body.map((b) => one(node, b))) : await one(node, body);
      return httpJson(payload, { dateS: typeof node.httpDateS === "function" ? node.httpDateS() : node.httpDateS });
    } catch (err) {
      if (err instanceof TransportDown) return httpJson({}, { status: 503 });
      throw err;
    }
  };
  fetchImpl.requests = requests;
  return fetchImpl;
}

/** A bare read client over one node: { provider, call(method, params) } (rejects like a JSON-RPC client would). */
export function evmProbe(node, provider = node.name) {
  return {
    provider,
    node,
    call: async (method, params = []) => {
      try {
        // a real client sees JSON: BigInt never crosses the wire
        return JSON.parse(JSON.stringify(await node.rpc(method, params) ?? null));
      } catch (err) {
        if (err instanceof RpcError) throw Object.assign(new Error(err.message), { code: err.code, data: err.data, rpcError: true });
        throw Object.assign(new Error(err.message), { transport: true });
      }
    },
  };
}
