/**
 * Wave 61 B10 (Lane B) — shared Stage 1 soak running totals (`apex.soak_metrics.v1`).
 *
 * Every non-sealed Stage 1 sleeve embeds one `soakMetrics` block in the status file it already writes, so a 24 h
 * DISARMED soak (`apex/stage1_dry_run_soak.py`) reads cumulative totals instead of point-in-time readings. This module
 * is observation only: it never signs, never sends, never reads keys or arming flags, and nothing it does can raise into
 * a bot's scan / send path (every public method catches and counts its own faults).
 *
 * Block schema (all counters are process-lifetime, reset on restart; readers sum positive deltas):
 *   schema                           "apex.soak_metrics.v1"
 *   sinceMs / asOfMs / uptimeMs      PC wall clock (ms) of counter start / of this snapshot / difference
 *   cyclesTotal                      completed scan cycles
 *   cyclesWithOpportunityTotal       cycles that saw >= 1 opportunity
 *   opportunitiesSeenTotal           sum of per-cycle opportunity counts (a setup visible for N cycles counts N times)
 *   simulatedNetProfitUsdMicroTotal  decimal integer STRING, USD * 1e6, floor-rounded, summed per cycle (upper bound)
 *   simulatedNetProfitUsdTotal       the same total as an exact decimal string with 6 places
 *   simulatedNetProfitBaseUnitsTotal {unit: decimal integer STRING} native-unit totals (e.g. "mist", "lamports", "wei")
 *   rpcCallsTotal / rpcErrorsTotal   RPC health observations (one per cycle that used RPC, unless a bot reports calls)
 *   rpc                              {healthy, consecutiveErrors, lastOkMs, lastErrorMs}
 *   errorsTotal / errorsByClass      error classes only (code / name / bot label), never messages, URLs or keys; a
 *                                    class that looks like it could carry a secret is counted as "Redacted"
 *   scanLatencyMs                    {p50, p95, max, samples, window}: nearest-rank over the last `window` cycles
 *   metricsFaultsTotal               faults inside this module (counted, never raised)
 *   pushTrigger                      OPTIONAL (W68): the runner's push-trigger health (`apex.push_trigger.v1`, see
 *                                    keepers_evm/push_trigger.mjs) when the runner attached one; absent otherwise
 * No floats are used for money: profit totals are BigInt, serialised as decimal strings.
 *
 * Schema compatibility: the `soakMetrics` block shape is unchanged since #534, so it stays `apex.soak_metrics.v1`
 * (readers that already parse v1 keep working). The separate main-loop heartbeat block from `createLoopHeartbeat` is
 * versioned on its own (`loop.schema`, see LOOP_HEARTBEAT_SCHEMA): v2 removed the writer-side `loop.alive` flag.
 */
import fs from "node:fs";
import path from "node:path";
import { randomUUID } from "node:crypto";

export const SOAK_METRICS_SCHEMA = "apex.soak_metrics.v1";
export const SOAK_LATENCY_WINDOW = 512;
export const SOAK_MAX_ERROR_CLASSES = 32;
/** v1 (#534, unlabelled) carried `loop.alive`; v2 drops it: liveness is judged by the reader, see createLoopHeartbeat. */
export const LOOP_HEARTBEAT_SCHEMA = "apex.loop_heartbeat.v2";
/** The fixed class counted for any error class that could carry a URL, credential or token. */
export const REDACTED_ERROR_CLASS = "Redacted";
export const MAX_ERROR_CLASS_LEN = 64;

const CLASS_RE = /^[A-Za-z0-9_.:-]{1,64}$/;
const UNIT_RE = /^[A-Za-z0-9_]{1,24}$/;
const DECIMAL_RE = /^([+-]?)(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d{1,4}))?$/;
const MAX_SAFE = Number.MAX_SAFE_INTEGER;
const MICRO_PER_WAD = 10n ** 12n;

const floorDiv = (a, b) => (a >= 0n ? a / b : -((-a + b - 1n) / b));
const addSafe = (a, b) => Math.min(MAX_SAFE, a + b);
const nonNegInt = (v) => (Number.isSafeInteger(v) && v >= 0 ? v : 0);

/** Exact decimal (string, bigint or finite number via its shortest repr) -> USD micros, floored. null when invalid. */
export function decimalToMicro(value) {
  if (typeof value === "bigint") return value * 1_000_000n;
  if (typeof value === "number" && !Number.isFinite(value)) return null;
  if (typeof value !== "number" && typeof value !== "string") return null;
  const m = DECIMAL_RE.exec(String(value).trim());
  if (!m || (m[2] === "" && (m[3] === undefined || m[3] === ""))) return null;
  const exp = Number(m[4] ?? 0);
  if (Math.abs(exp) > 60) return null;
  const digits = (m[2] || "0") + (m[3] ?? "");
  const scale = (m[3] ?? "").length - exp - 6; // value * 1e6 = digits * 10^-scale
  let mag = BigInt(digits);
  if (m[1] === "-") mag = -mag;
  if (scale <= 0) return mag * 10n ** BigInt(-scale);
  return floorDiv(mag, 10n ** BigInt(scale));
}

const formatMicro = (micro) => {
  const neg = micro < 0n;
  const abs = neg ? -micro : micro;
  return `${neg ? "-" : ""}${abs / 1_000_000n}.${String(abs % 1_000_000n).padStart(6, "0")}`;
};

// Any run of >= 20 token characters is treated as a possible key / token / hex secret, unless it is a plain identifier:
// `_`-separated words that are each single-case (lower or UPPER, digits allowed) and at most 16 chars, e.g.
// `ERR_SOCKET_CONNECTION_TIMEOUT` or `erc4626_donation_SCAN_FAILED`. A `-` inside a long run (UUID-style keys) or a
// mixed-case / long segment (base64url, hex keys) is never an identifier. `.` and `:` count as part of a run (a key
// split by dots or colons is still one run), and a segment of >= 12 hex chars holding both a digit and a letter is a
// hex key chunk, never a word (`erc4626` stays an identifier: `r` is not hex).
const LONG_RUN_RE = /[A-Za-z0-9_.:-]{20,}/g;
const IDENT_SEGMENT_RE = /^(?:[a-z0-9]{1,16}|[A-Z0-9]{1,16})$/;
const HEX_CHUNK_RE = /^(?=[0-9A-Fa-f]*[0-9])(?=[0-9A-Fa-f]*[A-Fa-f])[0-9A-Fa-f]{12,}$/;
const isIdentifierRun = (run) =>
  !run.includes("-") && run.split(/[_.:]/).every((seg) => seg === "" || (IDENT_SEGMENT_RE.test(seg) && !HEX_CHUNK_RE.test(seg)));

/** True when a raw error class could carry a URL, a credential or a token (it is then counted as REDACTED_ERROR_CLASS). */
export function looksSecret(raw) {
  const s = typeof raw === "string" ? raw : String(raw);
  if (s.length > MAX_ERROR_CLASS_LEN || s.includes("://") || s.includes("@")) return true;
  // runs are checked after the same sanitising the class gets, so `/`-separated pieces cannot hide by being short
  const runs = s.replace(/[^A-Za-z0-9_.:-]/g, "_").match(LONG_RUN_RE) ?? [];
  return runs.some((run) => !isIdentifierRun(run));
}

/**
 * A short, secret-free error class: `code`, else `name`, else the given label. Never the message. A value that could
 * carry a secret (contains `://` or `@`, is longer than MAX_ERROR_CLASS_LEN, or holds a >= 20-char token-like run that
 * is not a plain identifier) becomes REDACTED_ERROR_CLASS instead of a sanitised copy of the secret.
 */
export function errorClass(err, fallback = "Error") {
  try {
    const raw = typeof err === "string" ? err : err?.code ?? err?.name ?? fallback;
    const text = String(raw); // stringified once: a stateful toString cannot show one value to the check and another to the output
    if (looksSecret(text)) return REDACTED_ERROR_CLASS;
    const s = text.replace(/[^A-Za-z0-9_.:-]/g, "_");
    return CLASS_RE.test(s) ? s : "Error";
  } catch {
    return "Error";
  }
}

const nearestRank = (sorted, pct) => sorted[Math.min(sorted.length - 1, Math.max(0, Math.ceil((pct / 100) * sorted.length) - 1))];
const ms3 = (v) => Math.round(v * 1000) / 1000;

export class SoakMetrics {
  /**
   * @param {{nowFn?: () => number, window?: number, snapshotMinMs?: number}} [opts]
   *   snapshotMinMs: a snapshot is recomputed at most this often (cached in between) unless `force` is passed.
   */
  constructor({ nowFn = Date.now, window = SOAK_LATENCY_WINDOW, snapshotMinMs = 1000 } = {}) {
    this.nowFn = nowFn;
    this.window = Number.isSafeInteger(window) && window > 0 && window <= 65_536 ? window : SOAK_LATENCY_WINDOW;
    this.snapshotMinMs = Number.isSafeInteger(snapshotMinMs) && snapshotMinMs >= 0 ? snapshotMinMs : 1000;
    this.sinceMs = this.#now();
    this.cyclesTotal = 0;
    this.cyclesWithOpportunityTotal = 0;
    this.opportunitiesSeenTotal = 0;
    this.profitUsdMicro = 0n;
    this.profitBase = new Map();
    this.rpcCallsTotal = 0;
    this.rpcErrorsTotal = 0;
    this.rpc = { healthy: null, consecutiveErrors: 0, lastOkMs: null, lastErrorMs: null };
    this.errorsTotal = 0;
    this.errorsByClass = new Map();
    this.latency = [];
    this.latencyNext = 0;
    this.metricsFaultsTotal = 0;
    this.cached = null;
    this.cachedAtMs = null;
    this.pushTriggerFn = null;
  }

  /** W68: embed the runner's push-trigger health (`fn()` -> JSON-safe block) in every snapshot. Never throws. */
  attachPushTrigger(fn) {
    this.pushTriggerFn = typeof fn === "function" ? fn : null;
    this.cached = null;
    this.cachedAtMs = null;
  }

  #now() {
    try {
      const v = Number(this.nowFn());
      return Number.isFinite(v) ? Math.floor(v) : 0;
    } catch {
      return 0;
    }
  }

  #addProfit(p) {
    if (!p || typeof p !== "object") return;
    let micro = null;
    if (typeof p.usdMicro === "bigint") micro = p.usdMicro;
    else if (typeof p.usdWad === "bigint") micro = floorDiv(p.usdWad, MICRO_PER_WAD);
    else if (p.usd !== undefined && p.usd !== null) {
      micro = decimalToMicro(p.usd);
      if (micro === null) this.metricsFaultsTotal = addSafe(this.metricsFaultsTotal, 1);
    }
    if (micro !== null) this.profitUsdMicro += micro;
    if (typeof p.baseUnits === "bigint" && typeof p.unit === "string" && UNIT_RE.test(p.unit)) {
      if (this.profitBase.has(p.unit) || this.profitBase.size < 8) {
        this.profitBase.set(p.unit, (this.profitBase.get(p.unit) ?? 0n) + p.baseUnits);
      }
    }
  }

  #addError(cls) {
    const k = errorClass(cls);
    const key = this.errorsByClass.has(k) || this.errorsByClass.size < SOAK_MAX_ERROR_CLASSES ? k : "other";
    this.errorsByClass.set(key, addSafe(this.errorsByClass.get(key) ?? 0, 1));
    this.errorsTotal = addSafe(this.errorsTotal, 1);
  }

  /**
   * Record one completed cycle. Never throws.
   * @param {{latencyMs?: number, opportunities?: number, profit?: object|object[], rpcOk?: boolean|null,
   *          rpcCalls?: number, rpcErrors?: number, errors?: Array<string|Error>}} c
   *   profit entries: {usdMicro?: bigint, usdWad?: bigint, usd?: string|number, baseUnits?: bigint, unit?: string}
   */
  recordCycle(c = {}) {
    try {
      const now = this.#now();
      this.cyclesTotal = addSafe(this.cyclesTotal, 1);
      const opp = nonNegInt(Number(c.opportunities ?? 0));
      this.opportunitiesSeenTotal = addSafe(this.opportunitiesSeenTotal, opp);
      if (opp > 0) this.cyclesWithOpportunityTotal = addSafe(this.cyclesWithOpportunityTotal, 1);
      for (const p of Array.isArray(c.profit) ? c.profit : c.profit ? [c.profit] : []) this.#addProfit(p);
      if (c.rpcOk === true || c.rpcOk === false) {
        const calls = Math.max(1, nonNegInt(c.rpcCalls ?? 1));
        const errs = Math.min(calls, c.rpcOk ? nonNegInt(c.rpcErrors ?? 0) : Math.max(1, nonNegInt(c.rpcErrors ?? 1)));
        this.rpcCallsTotal = addSafe(this.rpcCallsTotal, calls);
        this.rpcErrorsTotal = addSafe(this.rpcErrorsTotal, errs);
        this.rpc.healthy = c.rpcOk;
        if (c.rpcOk) {
          this.rpc.consecutiveErrors = 0;
          this.rpc.lastOkMs = now;
        } else {
          this.rpc.consecutiveErrors = addSafe(this.rpc.consecutiveErrors, 1);
          this.rpc.lastErrorMs = now;
        }
      }
      for (const e of Array.isArray(c.errors) ? c.errors.slice(0, 64) : []) this.#addError(e);
      const lat = Number(c.latencyMs);
      if (Number.isFinite(lat) && lat >= 0) {
        if (this.latency.length < this.window) this.latency.push(lat);
        else this.latency[this.latencyNext] = lat;
        this.latencyNext = (this.latencyNext + 1) % this.window;
      }
    } catch {
      this.metricsFaultsTotal = addSafe(this.metricsFaultsTotal, 1);
    }
  }

  /** Record an error outside a cycle (e.g. a caught loop exception). Never throws. */
  recordError(cls) {
    try {
      this.#addError(cls);
    } catch {
      this.metricsFaultsTotal = addSafe(this.metricsFaultsTotal, 1);
    }
  }

  /** The JSON-safe block (cached for `snapshotMinMs`). Never throws; on an internal fault returns the last good block. */
  snapshot({ force = false } = {}) {
    const now = this.#now();
    if (!force && this.cached && this.cachedAtMs !== null && now - this.cachedAtMs < this.snapshotMinMs && now >= this.cachedAtMs) {
      if (!this.pushTriggerFn) return this.cached;
      // W68: the counters may be cached, the push-trigger health never is (a stale stream must show at once).
      try {
        return Object.freeze({ ...this.cached, pushTrigger: this.pushTriggerFn(now) });
      } catch {
        this.metricsFaultsTotal = addSafe(this.metricsFaultsTotal, 1);
        return this.cached;
      }
    }
    try {
      const sorted = [...this.latency].sort((a, b) => a - b);
      const block = {
        schema: SOAK_METRICS_SCHEMA,
        sinceMs: this.sinceMs,
        asOfMs: now,
        uptimeMs: Math.max(0, now - this.sinceMs),
        cyclesTotal: this.cyclesTotal,
        cyclesWithOpportunityTotal: this.cyclesWithOpportunityTotal,
        opportunitiesSeenTotal: this.opportunitiesSeenTotal,
        simulatedNetProfitUsdMicroTotal: this.profitUsdMicro.toString(),
        simulatedNetProfitUsdTotal: formatMicro(this.profitUsdMicro),
        simulatedNetProfitBaseUnitsTotal: Object.fromEntries([...this.profitBase].map(([u, v]) => [u, v.toString()])),
        rpcCallsTotal: this.rpcCallsTotal,
        rpcErrorsTotal: this.rpcErrorsTotal,
        rpc: { ...this.rpc },
        errorsTotal: this.errorsTotal,
        errorsByClass: Object.fromEntries(this.errorsByClass),
        scanLatencyMs: {
          p50: sorted.length ? ms3(nearestRank(sorted, 50)) : null,
          p95: sorted.length ? ms3(nearestRank(sorted, 95)) : null,
          max: sorted.length ? ms3(sorted[sorted.length - 1]) : null,
          samples: sorted.length,
          window: this.window,
        },
        metricsFaultsTotal: this.metricsFaultsTotal,
      };
      if (this.pushTriggerFn) {
        try {
          block.pushTrigger = this.pushTriggerFn(now);
        } catch {
          this.metricsFaultsTotal = addSafe(this.metricsFaultsTotal, 1);
          block.metricsFaultsTotal = this.metricsFaultsTotal;
        }
      }
      this.cached = Object.freeze(block);
      this.cachedAtMs = now;
      return this.cached;
    } catch {
      this.metricsFaultsTotal = addSafe(this.metricsFaultsTotal, 1);
      return this.cached ?? { schema: SOAK_METRICS_SCHEMA, sinceMs: this.sinceMs, asOfMs: now, metricsFaultsTotal: this.metricsFaultsTotal };
    }
  }
}

/** Elapsed ms between two `process.hrtime.bigint()` readings (statistic only). */
export const elapsedMs = (startNs, endNs = process.hrtime.bigint()) => Number(endNs - startNs) / 1e6;

/**
 * Main-loop heartbeat for a bot that otherwise writes only on change (meme_jito_bot).
 * `beat()` is called by the loop itself; `block()` reports `heartbeat_ms` = the last loop iteration (NOT the write
 * time), so a writer that keeps running while the loop is stuck can never make the loop look alive.
 *
 * Liveness is deliberately NOT persisted (`apex.loop_heartbeat.v2` removed v1's `loop.alive`): the writer stamps a beat
 * and writes in the same iteration, so any flag it computes is always true on disk. The READER judges liveness as
 * `reader_now_ms - heartbeat_ms <= threshold` on its own clock; `maxLoopGapMs` is only the writer's suggested threshold.
 * A null `heartbeat_ms` means the loop has never iterated (not alive).
 */
export function createLoopHeartbeat({ nowFn = Date.now, maxLoopGapMs = 60_000 } = {}) {
  let iterations = 0;
  let lastLoopMs = null;
  return {
    beat(nowMs = nowFn()) {
      iterations = addSafe(iterations, 1);
      lastLoopMs = Math.floor(Number(nowMs)) || 0;
    },
    block(nowMs = nowFn()) {
      const writtenMs = Math.floor(Number(nowMs)) || 0;
      return { heartbeat_ms: lastLoopMs, loop: { schema: LOOP_HEARTBEAT_SCHEMA, iterations, lastLoopMs, writtenMs, maxLoopGapMs } };
    },
  };
}

/** tmp file + fsync + rename in the same directory. Throws on failure (callers wanting "never throw" use the writer). */
export function writeJsonAtomic(filePath, body, fsImpl = fs) {
  const data = typeof body === "string" ? body : `${JSON.stringify(body)}\n`;
  fsImpl.mkdirSync(path.dirname(filePath), { recursive: true });
  const tmp = `${filePath}.${process.pid}.${randomUUID()}.tmp`;
  try {
    const fd = fsImpl.openSync(tmp, "wx", 0o600);
    try {
      fsImpl.writeFileSync(fd, data, "utf8");
      fsImpl.fsyncSync(fd);
    } finally {
      fsImpl.closeSync(fd);
    }
    fsImpl.renameSync(tmp, filePath);
  } catch (err) {
    try {
      fsImpl.unlinkSync(tmp);
    } catch {
      /* tmp may not exist */
    }
    throw err;
  }
}

/**
 * Throttled atomic JSON writer: at most one write per `minIntervalMs` unless forced; a failed write is counted in
 * `stats()` and returned as `{written: false, failed: true}`, never thrown into the caller.
 */
export function createThrottledJsonWriter({ filePath, minIntervalMs = 15_000, nowFn = Date.now, serialize = null, fsImpl = fs } = {}) {
  const s = { writesTotal: 0, skippedTotal: 0, failuresTotal: 0, lastWriteMs: null, lastFailureClass: null };
  let lastAttemptMs = null;
  const due = (now = nowFn()) => lastAttemptMs === null || now - lastAttemptMs >= minIntervalMs || now < lastAttemptMs;
  return {
    due,
    write(obj, { force = false } = {}) {
      const now = nowFn();
      if (!force && !due(now)) {
        s.skippedTotal = addSafe(s.skippedTotal, 1);
        return { written: false, failed: false };
      }
      lastAttemptMs = now;
      try {
        writeJsonAtomic(filePath, serialize ? serialize(obj) : obj, fsImpl);
        s.writesTotal = addSafe(s.writesTotal, 1);
        s.lastWriteMs = now;
        return { written: true, failed: false };
      } catch (err) {
        s.failuresTotal = addSafe(s.failuresTotal, 1);
        s.lastFailureClass = errorClass(err, "WRITE_FAILED");
        return { written: false, failed: true };
      }
    },
    stats: () => ({ ...s }),
  };
}
