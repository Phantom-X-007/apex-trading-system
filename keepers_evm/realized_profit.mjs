/**
 * W69 (Lane B) — realized profit, read from the V3 executor's own ProfitSwept logs. Observation only: this module never
 * signs, never sends, and reads no key or arming flag.
 *
 * Spec. Every amount is an exact BigInt, written as a decimal string. No floats and no prices.
 *   event ProfitSwept(bytes32 indexed path, address indexed token, uint256 profit, address indexed treasury)
 *   (contracts/ApexAtomicFlashExecutorV3.sol, emitted by _settle after `profit` of `token` was sent to the treasury)
 *   topics = [keccak256(PROFIT_SWEPT_SIGNATURE), path, token, treasury]; data = one 32-byte word: profit, above zero
 * For each landed transaction, once per hash:
 *   sweptByToken[token] += profit   token base units; only logs emitted by the configured executor count
 *   gasPaidWei          += gasUsed x effectiveGasPrice, plus the rollup fee the signer models (the signer hands it in)
 * Status adds netNativeWei = (sweptByToken summed over tokens that are 1:1 with native wei) - gasPaidWei. Every other
 * token stays in its own units: turning it into wei needs a price, and a price would make this an estimate.
 *
 * States, per hash: UNSEEN -> RECORDED (durable) on a valid receipt with at least one sweep. RECORDED stays RECORDED
 * (DUPLICATE, no write). Anything else leaves it UNSEEN and writes nothing.
 * Invariants:
 *   I1 the totals equal the sum of every recorded entry, and each hash is recorded at most once
 *   I2 the file is always one whole state, the older or the newer (tmp + fsync + rename, then read back)
 *   I3 memory changes only after the read-back, so a failed write changes nothing and the caller retries
 *   I4 the signer records BEFORE it settles its pending record or heals its nonce mark, so a crash between the two is
 *      a DUPLICATE on restart, never a loss
 * The topic hash is passed in (the signer computes it): this file imports nothing from the signer, which imports it.
 */
import fs from "node:fs";
import path from "node:path";

export const REALIZED_PROFIT_SCHEMA = "apex.realized_profit.v1";
export const PROFIT_SWEPT_SIGNATURE = "ProfitSwept(bytes32,address,uint256,address)";
/** The executor's sentinel for the native coin (ApexAtomicFlashExecutorV3.NATIVE): always 1:1 with wei. */
export const NATIVE_TOKEN = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee";
/**
 * Entries kept for the per-hash duplicate check and for audit. The signer only ever offers the hash of its one pending
 * record or of a nonce-mark candidate at the current nonce, so a hash this many sweeps old can never be offered again.
 */
export const REALIZED_RECENT_MAX = 1024;
/** Skips that mean a landed executor transaction could not be read (the rest are ordinary: reverted, not ours, seen). */
const ANOMALIES = new Set(["MALFORMED_LOG", "NO_SWEEP", "GAS_UNKNOWN"]);

const lc = (s) => String(s ?? "").toLowerCase();
const ADDRESS_RE = /^0x[0-9a-f]{40}$/;
const ADDRESS_WORD_RE = /^0x0{24}[0-9a-f]{40}$/;
const WORD_RE = /^0x[0-9a-f]{64}$/;
const QTY_RE = /^0x[0-9a-f]{1,64}$/;
const isDec = (v) => typeof v === "string" && /^\d{1,78}$/.test(v);

export const realizedProfitPath = (stateDir, chainId, address) => path.join(stateDir, `realized_profit_${chainId}_${lc(address)}.json`);

/**
 * The ProfitSwept logs `executor` emitted in the mined, successful receipt of `hash`: { sweeps: [{ path, token, profit,
 * treasury }] }, else { reason }. A log from any other address is ignored, whatever its topics say. One malformed
 * executor log refuses the whole receipt.
 */
export function decodeProfitSweeps(receipt, { hash, executor, topic0 }) {
  const h = lc(hash);
  const ex = lc(executor);
  if (!receipt || typeof receipt !== "object" || !WORD_RE.test(h) || lc(receipt.transactionHash) !== h) return { reason: "NO_RECEIPT" };
  if (receipt.status === "0x0") return { reason: "REVERTED" };
  if (receipt.status !== "0x1" || !QTY_RE.test(lc(receipt.blockNumber))) return { reason: "RECEIPT_INVALID" };
  if (receipt.to !== undefined && receipt.to !== null && lc(receipt.to) !== ex) return { reason: "NOT_EXECUTOR_TX" };
  if (!Array.isArray(receipt.logs)) return { reason: "NO_LOGS" };
  const sweeps = [];
  for (const log of receipt.logs) {
    if (!log || typeof log !== "object" || !ADDRESS_RE.test(lc(log.address)) || !Array.isArray(log.topics)) return { reason: "MALFORMED_LOG" };
    if (lc(log.address) !== ex || lc(log.topics[0]) !== lc(topic0)) continue;
    const [, pathWord, token, treasury] = log.topics.map(lc);
    const data = lc(log.data);
    const shaped = log.topics.length === 4 && WORD_RE.test(pathWord) && ADDRESS_WORD_RE.test(token) && ADDRESS_WORD_RE.test(treasury) && WORD_RE.test(data);
    const foreign = log.removed === true || (log.transactionHash !== undefined && lc(log.transactionHash) !== h);
    if (!shaped || foreign || BigInt(data) === 0n) return { reason: "MALFORMED_LOG" };
    sweeps.push({ path: pathWord, token: `0x${token.slice(26)}`, profit: BigInt(data).toString(), treasury: `0x${treasury.slice(26)}` });
  }
  return sweeps.length ? { sweeps } : { reason: "NO_SWEEP" };
}

/** The house durable write: temp file, fsync, atomic rename, then the directory (not supported on Windows). */
function writeDurable(fsImpl, file, text) {
  fsImpl.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.${process.pid}.tmp`;
  const fd = fsImpl.openSync(tmp, "w");
  try {
    fsImpl.writeSync(fd, text);
    fsImpl.fsyncSync(fd);
  } finally {
    fsImpl.closeSync(fd);
  }
  fsImpl.renameSync(tmp, file);
  try {
    const dfd = fsImpl.openSync(path.dirname(file), "r");
    try {
      fsImpl.fsyncSync(dfd);
    } finally {
      fsImpl.closeSync(dfd);
    }
  } catch {
    // the file itself was fsync'd before the rename
  }
}

/** A ledger file's text -> its state; throws on anything that is not a whole, well-formed ledger of this chain. */
function parseLedger(raw, chainId) {
  const d = JSON.parse(raw);
  const plain = (o) => o !== null && typeof o === "object" && !Array.isArray(o);
  const ok = plain(d) && d.schema === REALIZED_PROFIT_SCHEMA && d.chainId === chainId && Number.isSafeInteger(d.sweptTxs) && d.sweptTxs >= 0
    && isDec(d.gasPaidWei) && plain(d.sweptByToken) && Object.entries(d.sweptByToken).every(([t, v]) => ADDRESS_RE.test(t) && isDec(v))
    && Array.isArray(d.recent) && d.recent.length <= d.sweptTxs && d.recent.every((e) => plain(e) && WORD_RE.test(e.hash));
  if (!ok) throw new Error("not a valid ledger");
  return { sweptTxs: d.sweptTxs, gasPaidWei: BigInt(d.gasPaidWei), sweptByToken: new Map(Object.entries(d.sweptByToken).map(([t, v]) => [t, BigInt(v)])), recent: d.recent };
}

/**
 * The durable realized-profit ledger of one (chain, signer). record() never throws. It returns
 *   { ok: true, recorded: true, entry }             a new entry is on disk
 *   { ok: true, recorded: false, reason, anomaly }  nothing to record, nothing written (anomaly: a landed executor
 *                                                   transaction that could not be read)
 *   { ok: false, recorded: false, reason }          a valid new entry could NOT be made durable: the caller must not
 *                                                   settle, and offers the same receipt again later
 */
export function createRealizedProfitLedger(file, { chainId, executor, topic0, fsImpl = fs } = {}) {
  const ex = lc(executor);
  if (!Number.isSafeInteger(chainId) || chainId <= 0 || !ADDRESS_RE.test(ex) || !WORD_RE.test(lc(topic0))) {
    throw new TypeError("realized profit ledger needs a chain id, an executor address and the event topic");
  }
  let state = { sweptTxs: 0, gasPaidWei: 0n, sweptByToken: new Map(), recent: [] };
  let corrupt = null;
  try {
    state = parseLedger(fsImpl.readFileSync(file, "utf8"), chainId);
  } catch (err) {
    if (err?.code !== "ENOENT") corrupt = err?.code ? `unreadable (${String(err.code).slice(0, 20)})` : "not a valid ledger";
  }
  const skipped = new Map();
  const skip = (reason) => {
    skipped.set(reason, (skipped.get(reason) ?? 0) + 1);
    return { ok: true, recorded: false, reason, anomaly: ANOMALIES.has(reason) };
  };
  const problem = () => (corrupt ? `REALIZED_LEDGER_CORRUPT: ${path.basename(file)} is ${corrupt}; move it aside (the totals then restart from zero)` : null);
  return {
    file,
    record({ hash, receipt, gasPaidWei }) {
      const h = lc(hash);
      const d = decodeProfitSweeps(receipt, { hash: h, executor: ex, topic0 });
      if (d.reason) return skip(d.reason);
      // the gas leg is only what the receipt proves: both fields present, and the signer's figure never below their product
      const proven = QTY_RE.test(lc(receipt.gasUsed)) && QTY_RE.test(lc(receipt.effectiveGasPrice));
      if (!proven || typeof gasPaidWei !== "bigint" || gasPaidWei < BigInt(receipt.gasUsed) * BigInt(receipt.effectiveGasPrice)) return skip("GAS_UNKNOWN");
      // a ledger that cannot be read cannot say which hashes it already counted: record nothing rather than twice
      if (corrupt) return { ok: false, recorded: false, reason: problem() };
      if (state.recent.some((e) => e.hash === h)) return skip("DUPLICATE");
      const entry = { hash: h, blockNumber: BigInt(receipt.blockNumber).toString(), gasPaidWei: gasPaidWei.toString(), sweeps: d.sweeps };
      const next = {
        sweptTxs: state.sweptTxs + 1, gasPaidWei: state.gasPaidWei + gasPaidWei, sweptByToken: new Map(state.sweptByToken),
        recent: [...state.recent, entry].slice(-REALIZED_RECENT_MAX),
      };
      for (const s of d.sweeps) next.sweptByToken.set(s.token, (next.sweptByToken.get(s.token) ?? 0n) + BigInt(s.profit));
      const text = `${JSON.stringify({
        schema: REALIZED_PROFIT_SCHEMA, chainId, sweptTxs: next.sweptTxs, gasPaidWei: next.gasPaidWei.toString(),
        sweptByToken: Object.fromEntries([...next.sweptByToken].map(([t, v]) => [t, v.toString()])), recent: next.recent,
      })}\n`;
      try {
        writeDurable(fsImpl, file, text);
        if (fsImpl.readFileSync(file, "utf8") !== text) throw new Error("read-back mismatch");
      } catch {
        return { ok: false, recorded: false, reason: `REALIZED_LEDGER_UNWRITABLE: ${path.basename(file)}` };
      }
      state = next;
      return { ok: true, recorded: true, entry };
    },
    /**
     * The JSON-safe status block. `isNativeToken(chainId, token)` names the tokens that are 1:1 with native wei (the
     * wrapped native coin); the executor's NATIVE sentinel always is. Never throws.
     */
    status({ isNativeToken = null } = {}) {
      let nativeSwept = 0n;
      for (const [token, amount] of state.sweptByToken) {
        let native = token === NATIVE_TOKEN;
        try {
          native ||= typeof isNativeToken === "function" && isNativeToken(chainId, token) === true;
        } catch {
          // unknown: the token stays in its own units
        }
        if (native) nativeSwept += amount;
      }
      const last = state.recent.at(-1) ?? null;
      return {
        sweptTxs: state.sweptTxs,
        sweptByToken: Object.fromEntries([...state.sweptByToken].map(([t, v]) => [t, v.toString()])),
        gasPaidWei: state.gasPaidWei.toString(),
        nativeSweptWei: nativeSwept.toString(),
        netNativeWei: (nativeSwept - state.gasPaidWei).toString(),
        lastHash: last?.hash ?? null,
        lastBlockNumber: last?.blockNumber ?? null,
        skippedThisSession: Object.fromEntries(skipped),
        problem: problem(),
      };
    },
  };
}
