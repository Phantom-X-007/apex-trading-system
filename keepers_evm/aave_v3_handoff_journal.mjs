/**
 * APEX W69 (Lane B) — Aave v3 liquidation handoff journal (#833 round 2, Codex R6). Ships DISARMED: it signs and
 * sends nothing; it only decides which SIMULATED_READY Aave plans keeper_runner may hand to the armed session.
 *
 * R6 ONCE (the rule, stated once): a plan id reaches live.execute AT MOST ONCE, across cycles and restarts, whatever
 * happened to the transaction afterwards (pending, mined, dropped, never sent). The signer's own pending journal only
 * holds while the first transaction is unreconciled; this journal sits at the forwarding boundary, in front of it:
 *   1. LOOKUP FIRST  the whole file is read and validated every time (a fresh process reads the same file);
 *   2. RECORD        every new plan id is appended (one write, fsync'd) BEFORE any plan is handed over;
 *   3. HAND OVER     only plans whose record is durably on disk are returned for live.execute.
 * A plan id already in the file is refused AAVE_PLAN_ALREADY_FORWARDED, in every later cycle and after any restart.
 * A crash between RECORD and HAND OVER leaves the plan recorded and never handed over: at-most-once, never
 * at-least-once (the opportunity is lost, never doubled; the next block's pin is a new plan id).
 * Fail closed: an unreadable or corrupt file (any line that is not a valid record, a torn last line included), a
 * failed append, or a plan whose id does not bind its own fields refuses every plan of the call (no forwarding)
 * until an operator repairs or removes the file.
 *
 * Plan id (aaveV3PlanId): "aave_v3_liquidation:<chainId>:<keccak256 of chainId|borrower|debtAsset|collateralAsset|
 * pinned block hash|calldata keccak>": it binds the chain, the borrower, both assets, the pin and the exact calldata.
 * #848 (Compound v3 absorb + buyCollateral, R6): the SAME journal (one file, one rule) serves every source in
 * HANDOFF_PLAN_SOURCES; only the source tag and the three bound addresses differ. compoundV3PlanId:
 * "compound_v3_absorb_buy:<chainId>:<keccak256 of chainId|comet|baseToken|asset|pinned block hash|calldata keccak>" (the
 * absorbed accounts are in the calldata, so the calldata keccak binds them). The AAVE_* codes below apply to every source.
 *
 * Bound: per chain the file keeps the records whose pinned block is within AAVE_HANDOFF_RETAIN_BLOCKS (50,000) of the
 * newest pinned block recorded on that chain, at most AAVE_HANDOFF_MAX_ENTRIES_PER_CHAIN (10,000) records per chain
 * after a compaction (the newest pins kept). Compaction (an fsync'd atomic rewrite) runs only when a record is more than
 * 2 x AAVE_HANDOFF_RETAIN_BLOCKS behind or a chain exceeds the entry cap, so between compactions a chain holds at most
 * 2 x 50,000 blocks of records and its cap plus one call's plans. Every compaction raises that chain's FLOOR (written
 * in the file) to the oldest pin it kept, and a plan pinned below its chain's floor is refused
 * AAVE_PLAN_PIN_BELOW_JOURNAL_FLOOR: a pruned plan id can never be handed over again. (The signer refuses any plan more
 * than SCAN_SIGNER_MAX_HEAD_DRIFT_BLOCKS = 3 blocks behind its head, so the floor never refuses a plan it would sign.)
 */
import fs from "node:fs";
import path from "node:path";

import { atomicWriteFileSync, keccak256 } from "../evm_hidden_edges_bot/rpc_and_safety.mjs";

export const AAVE_HANDOFF_JOURNAL_FILE = "aave_v3_handoff_journal.jsonl";
export const AAVE_HANDOFF_JOURNAL_SCHEMA = "APEX_AAVE_V3_HANDOFF_V1";
export const AAVE_HANDOFF_RETAIN_BLOCKS = 50_000n;
export const AAVE_HANDOFF_MAX_ENTRIES_PER_CHAIN = 10_000;
export const AAVE_PLAN_SOURCE = "aave_v3_liquidation";
export const COMPOUND_PLAN_SOURCE = "compound_v3_absorb_buy";
/** #848: every plan source this journal admits, and the three addresses (in order) its plan id binds. */
export const HANDOFF_PLAN_SOURCES = Object.freeze({
  [AAVE_PLAN_SOURCE]: (p) => [p?.borrower, p?.debtAsset, p?.collateralAsset],
  [COMPOUND_PLAN_SOURCE]: (p) => [p?.comet, p?.baseToken, p?.asset],
});
const knownSource = (s) => typeof s === "string" && Object.hasOwn(HANDOFF_PLAN_SOURCES, s);
/** The journal's refusal codes (closed list; each refuses that plan only unless it says "every plan"). */
export const AAVE_HANDOFF_CODES = Object.freeze([
  "AAVE_PLAN_ALREADY_FORWARDED", "AAVE_PLAN_PIN_BELOW_JOURNAL_FLOOR", "AAVE_PLAN_ID_UNBOUND",
  "AAVE_HANDOFF_JOURNAL_UNREADABLE", "AAVE_HANDOFF_JOURNAL_CORRUPT", "AAVE_HANDOFF_JOURNAL_WRITE_FAILED", // every plan
]);

const ADDR_RE = /^0x[0-9a-f]{40}$/;
const HASH_RE = /^0x[0-9a-f]{64}$/;
const DEC_RE = /^(0|[1-9][0-9]{0,30})$/;
const ID_RE = /^(aave_v3_liquidation|compound_v3_absorb_buy):[1-9][0-9]{0,15}:0x[0-9a-f]{64}$/;
/** The source an id names (null for anything that is not a well-formed id). */
const sourceOfId = (id) => (typeof id === "string" && ID_RE.test(id) ? id.slice(0, id.indexOf(":")) : null);
const MAX_FILE_BYTES = 64 * 1024 * 1024;

/** The bound plan id of a known `source` (see the module comment). Every field must already be canonical (lower-case hex). */
export function handoffPlanId({ source, chainId, addresses, pinHash, calldataKeccak }) {
  if (!knownSource(source) || !Array.isArray(addresses) || addresses.length !== 3) return null;
  if (!Number.isSafeInteger(chainId) || chainId <= 0) return null;
  if (![...addresses, pinHash, calldataKeccak].every((x) => typeof x === "string")) return null; // strings only: nothing is converted
  const parts = addresses.map((a) => a.toLowerCase());
  const pin = pinHash.toLowerCase();
  const cdk = calldataKeccak.toLowerCase();
  if (!parts.every((a) => ADDR_RE.test(a)) || !HASH_RE.test(pin) || !HASH_RE.test(cdk)) return null;
  const digest = keccak256(Buffer.from([String(chainId), ...parts, pin, cdk].join("|"), "utf8"));
  return `${source}:${chainId}:${digest.toLowerCase()}`;
}
export const aaveV3PlanId = ({ chainId, borrower, debtAsset, collateralAsset, pinHash, calldataKeccak }) => handoffPlanId({ source: AAVE_PLAN_SOURCE, chainId, addresses: [borrower, debtAsset, collateralAsset], pinHash, calldataKeccak });
/** #848: the Compound v3 absorb + buyCollateral plan id (the absorbed accounts are bound through the calldata keccak). */
export const compoundV3PlanId = ({ chainId, comet, baseToken, asset, pinHash, calldataKeccak }) => handoffPlanId({ source: COMPOUND_PLAN_SOURCE, chainId, addresses: [comet, baseToken, asset], pinHash, calldataKeccak });

/** The record a plan becomes (null: its id does not bind its own fields or its calldata). */
function recordOf(plan) {
  if (!plan || typeof plan !== "object" || typeof plan.data !== "string" || !/^0x(?:[0-9a-fA-F]{2})+$/.test(plan.data)) return null;
  const cdk = keccak256(Buffer.from(plan.data.slice(2), "hex")).toLowerCase();
  if (!knownSource(plan.source)) return null;
  const id = handoffPlanId({ source: plan.source, chainId: plan.chainId, addresses: HANDOFF_PLAN_SOURCES[plan.source](plan), pinHash: plan.pricedAtBlockHash, calldataKeccak: cdk });
  if (id === null || plan.id !== id || plan.calldataKeccak !== cdk || typeof plan.pricedAtBlock !== "bigint" || plan.pricedAtBlock < 0n) return null;
  return { k: "fwd", id, chainId: plan.chainId, pin: plan.pricedAtBlock.toString(), pinHash: plan.pricedAtBlockHash.toLowerCase(), calldataKeccak: cdk };
}

/** `x` is a string that matches `re`. The type is checked BEFORE the pattern: a regex test converts its argument, so
 *  `["0xab.."]` (a one-element array) or a number would otherwise pass as the string it converts to. */
const str = (x, re) => typeof x === "string" && re.test(x);
/** A journal line's JSON value is exactly one record: every field has its JSON type and its canonical form; no extra keys. */
function validRecord(r) {
  if (r === null || typeof r !== "object" || Array.isArray(r)) return false;
  if (r.k === "fwd") {
    return Object.keys(r).length === 6 && str(r.id, ID_RE) && Number.isSafeInteger(r.chainId) && r.chainId > 0
      && r.id.startsWith(`${sourceOfId(r.id)}:${r.chainId}:`) && str(r.pin, DEC_RE) && str(r.pinHash, HASH_RE) && str(r.calldataKeccak, HASH_RE);
  }
  if (r.k === "floor") {
    return Object.keys(r).length === 3 && r.schema === AAVE_HANDOFF_JOURNAL_SCHEMA && r.floors !== null && typeof r.floors === "object"
      && !Array.isArray(r.floors) && Object.entries(r.floors).every(([c, b]) => /^[1-9][0-9]{0,15}$/.test(c) && str(b, DEC_RE));
  }
  return false;
}

/** Reads and validates the whole file -> { ok: true, ids, floors, records } | { ok: false, code }. Never throws. */
function load(file, fsImpl) {
  let raw;
  try {
    const st = fsImpl.statSync(file);
    if (!st.isFile() || st.size > MAX_FILE_BYTES) return { ok: false, code: "AAVE_HANDOFF_JOURNAL_UNREADABLE" };
    raw = fsImpl.readFileSync(file, "utf8");
  } catch (e) {
    if (e?.code === "ENOENT") return { ok: true, ids: new Set(), floors: new Map(), records: [] };
    return { ok: false, code: "AAVE_HANDOFF_JOURNAL_UNREADABLE" };
  }
  if (raw.length && !raw.endsWith("\n")) return { ok: false, code: "AAVE_HANDOFF_JOURNAL_CORRUPT" }; // a torn last line
  const ids = new Set();
  const floors = new Map();
  const records = [];
  const lines = raw.length ? raw.slice(0, -1).split("\n") : [];
  for (let i = 0; i < lines.length; i++) {
    let r;
    try {
      r = JSON.parse(lines[i]);
    } catch {
      return { ok: false, code: "AAVE_HANDOFF_JOURNAL_CORRUPT" };
    }
    if (!validRecord(r) || (r.k === "floor" && i !== 0)) return { ok: false, code: "AAVE_HANDOFF_JOURNAL_CORRUPT" };
    if (r.k === "floor") {
      for (const [c, b] of Object.entries(r.floors)) floors.set(Number(c), BigInt(b));
      continue;
    }
    ids.add(r.id);
    records.push(r);
  }
  return { ok: true, ids, floors, records };
}

/** Durable append of `lines` (one write, fsync'd; the file is created if missing). Throws on any failure. */
function appendDurably(file, text, fsImpl) {
  fsImpl.mkdirSync(path.dirname(file), { recursive: true });
  const fd = fsImpl.openSync(file, "a");
  try {
    let off = 0;
    const buf = Buffer.from(text, "utf8");
    while (off < buf.length) off += fsImpl.writeSync(fd, buf, off, buf.length - off);
    fsImpl.fsyncSync(fd);
  } finally {
    fsImpl.closeSync(fd);
  }
}

/** Compaction (see the module comment): null when nothing needs pruning, else the new file body. */
function compacted(records, floors, { retain, maxPerChain }) {
  const byChain = new Map();
  for (const r of records) (byChain.get(r.chainId) ?? byChain.set(r.chainId, []).get(r.chainId)).push(r);
  let needed = false;
  const kept = [];
  const nextFloors = new Map(floors);
  for (const [cid, rs] of byChain) {
    const pins = rs.map((r) => BigInt(r.pin));
    const max = pins.reduce((a, b) => (b > a ? b : a));
    const min = pins.reduce((a, b) => (b < a ? b : a));
    if (max - min <= 2n * retain && rs.length <= maxPerChain) {
      kept.push(...rs);
      continue;
    }
    needed = true;
    const sorted = rs.slice().sort((a, b) => (BigInt(b.pin) > BigInt(a.pin) ? 1 : BigInt(b.pin) < BigInt(a.pin) ? -1 : 0));
    let floor = max > retain ? max - retain : 0n;
    const prev = nextFloors.get(cid) ?? 0n;
    if (floor < prev) floor = prev;
    let keep = sorted.filter((r) => BigInt(r.pin) >= floor);
    if (keep.length > maxPerChain) {
      // Over the cap: keep the newest half-cap heights' worth. `cut` is the pin of the (cap / 2)-th newest record.
      // Records sharing the cut height are kept only if the cap still holds; otherwise the floor goes ONE ABOVE the cut
      // and the whole cut height is dropped (fewer than cap / 2 records are above it). Every dropped record is below
      // the new floor, so its plan id stays refused; a new plan pinned at a dropped height is refused too (fail closed).
      const cut = BigInt(keep[Math.max(1, Math.floor(maxPerChain / 2)) - 1].pin);
      floor = keep.filter((r) => BigInt(r.pin) >= cut).length <= maxPerChain ? cut : cut + 1n;
      keep = keep.filter((r) => BigInt(r.pin) >= floor);
    }
    nextFloors.set(cid, floor);
    kept.push(...keep.reverse());
  }
  if (!needed) return null;
  const head = { k: "floor", schema: AAVE_HANDOFF_JOURNAL_SCHEMA, floors: Object.fromEntries([...nextFloors].map(([c, b]) => [String(c), b.toString()])) };
  return [head, ...kept].map((r) => JSON.stringify(r)).join("\n") + "\n";
}

const refusal = (plan, reason) => ({
  id: typeof plan?.id === "string" && ID_RE.test(plan.id) ? plan.id : "?", chainId: Number.isSafeInteger(plan?.chainId) ? plan.chainId : null,
  kind: plan?.kind === "V3" ? "V3" : null, source: knownSource(plan?.source) ? plan.source : AAVE_PLAN_SOURCE, outcome: "SKIPPED", reason,
});

/**
 * The forwarding boundary's journal for one keeper state dir. admit(plans) -> { forward, refused, compactionFailed }:
 * `forward` = the plans whose record is now durably on disk (hand them over, once); `refused` = status rows (closed
 * codes only). Never throws.
 */
export function openAaveV3HandoffJournal({ dir, fsImpl = fs, retainBlocks = AAVE_HANDOFF_RETAIN_BLOCKS, maxEntriesPerChain = AAVE_HANDOFF_MAX_ENTRIES_PER_CHAIN } = {}) {
  const file = typeof dir === "string" && dir.trim() ? path.join(dir, AAVE_HANDOFF_JOURNAL_FILE) : null;
  return {
    file,
    admit(plans) {
      const list = (Array.isArray(plans) ? plans : []).filter(Boolean);
      if (!list.length) return { forward: [], refused: [], compactionFailed: false };
      const all = (code) => ({ forward: [], refused: list.map((p) => refusal(p, code)), compactionFailed: false });
      try {
        return admitChecked(list, all);
      } catch {
        // "never throws" is enforced here, not assumed: anything unexpected forwards nothing (a record that was already
        // appended stays recorded and is never handed over: at-most-once)
        return all("AAVE_HANDOFF_JOURNAL_CORRUPT");
      }
    },
  };
  function admitChecked(list, all) {
    {
      if (file === null) return all("AAVE_HANDOFF_JOURNAL_UNREADABLE");
      const j = load(file, fsImpl);
      if (!j.ok) return all(j.code); // LOOKUP FIRST: an unreadable / corrupt journal forwards nothing
      const fresh = [];
      const refused = [];
      const seen = new Set(j.ids);
      for (const p of list) {
        const rec = recordOf(p);
        if (rec === null) refused.push(refusal(p, "AAVE_PLAN_ID_UNBOUND"));
        else if (seen.has(rec.id)) refused.push(refusal(p, "AAVE_PLAN_ALREADY_FORWARDED"));
        else if (p.pricedAtBlock < (j.floors.get(p.chainId) ?? 0n)) refused.push(refusal(p, "AAVE_PLAN_PIN_BELOW_JOURNAL_FLOOR"));
        else {
          seen.add(rec.id);
          fresh.push({ p, rec });
        }
      }
      if (!fresh.length) return { forward: [], refused, compactionFailed: false };
      try {
        appendDurably(file, fresh.map(({ rec }) => `${JSON.stringify(rec)}\n`).join(""), fsImpl); // RECORD, then hand over
      } catch {
        return { forward: [], refused: [...refused, ...fresh.map(({ p }) => refusal(p, "AAVE_HANDOFF_JOURNAL_WRITE_FAILED"))], compactionFailed: false };
      }
      let compactionFailed = false;
      const body = compacted([...j.records, ...fresh.map(({ rec }) => rec)], j.floors, { retain: retainBlocks, maxPerChain: maxEntriesPerChain });
      if (body !== null) {
        try {
          atomicWriteFileSync(file, body); // fsync + atomic rename: the old file or the new one, never a mix
        } catch {
          compactionFailed = true; // the appended records are already durable; the next call retries
        }
      }
      return { forward: fresh.map(({ p }) => p), refused, compactionFailed };
    }
  }
}

const CODE_RE = /^[A-Z][A-Z0-9_]{0,63}$/;
const TXH_RE = /^0x[0-9a-f]{64}$/;
/**
 * R4 at the boundary: what keeper_status.json may hold of the Aave-only live.execute call. Only closed-form fields
 * survive (codes, hashes, integers); free text (`detail`, `error`, relay rejections, probes) is dropped, so no
 * provider-echoed byte reaches the status file through this path either.
 */
export function aaveHandoffStatus(res) {
  const n = (x) => (Number.isSafeInteger(x) && x >= 0 ? x : 0);
  const dec = (x) => (typeof x === "string" && DEC_RE.test(x) ? x : undefined);
  const row = (r) => {
    const o = {
      id: typeof r?.id === "string" && ID_RE.test(r.id) ? r.id : "?",
      chainId: Number.isSafeInteger(r?.chainId) ? r.chainId : null,
      kind: r?.kind === "V3" ? "V3" : null,
      source: sourceOfId(r?.id) ?? (knownSource(r?.source) ? r.source : AAVE_PLAN_SOURCE),
      outcome: typeof r?.outcome === "string" && CODE_RE.test(r.outcome) ? r.outcome : "UNKNOWN",
      reason: typeof r?.reason === "string" && CODE_RE.test(r.reason) ? r.reason : null,
    };
    if (typeof r?.txHash === "string" && TXH_RE.test(r.txHash.toLowerCase())) o.txHash = r.txHash.toLowerCase();
    if (Number.isSafeInteger(r?.nonce) && r.nonce >= 0) o.nonce = r.nonce;
    for (const k of ["gasLimit", "maxFeePerGas", "maxPriorityFeePerGas"]) if (dec(r?.[k]) !== undefined) o[k] = r[k];
    return o;
  };
  return {
    planned: n(res?.planned), broadcast: n(res?.broadcast), skipped: n(res?.skipped),
    results: (Array.isArray(res?.results) ? res.results : []).map(row),
    ...(res?.error !== undefined ? { error: "AAVE_LIVE_EXECUTION_ERROR" } : {}),
  };
}
