/**
 * Shield-calibration pool probes near T0 + 24 h (Wave 62 B15, LB11; Pure Lane A, read-only).
 *
 * Rule `dead_at_24h.v1` (`apex/meme_desk/shield_outcomes.label_dead_at_24h`) needs a terminal liquidity (and
 * ideally holder) observation whose source time is within the last hour before `T0 + 24 h` and whose receipt is
 * no later than the horizon. A dead token stops producing events, so without a probe its label stays
 * `UNDETERMINED` (`NO_TERMINAL_LIQUIDITY`) and the shield can never be calibrated on the mints that matter most.
 *
 * This scheduler tracks every launch the relay emits and, at `T0 + 23 h 30 m` and `T0 + 24 h - 60 s` (the second
 * probe still lands inside the horizon; a probe *at* 24 h would arrive after it and not count), calls a caller-
 * supplied read-only `probePool` and turns its answer into one ordinary relay frame: the stored launch plus a
 * `liquidity` and a `holders` event stamped on the receipt clock. The frame goes through the relay's normal
 * validation and `feed.jsonl` path, so the Python bridge and the JS runner read it like any other frame.
 *
 * No keys, no signing, no network of its own: the pool reader is injected (read-only RPC on the owner's server).
 */
import { createHash } from "node:crypto";

import { counter } from "../meme_jito_bot/meme_rpc_jito.mjs";

export const DEAD_AT_24H_RULE = "dead_at_24h.v1";
const HOUR_MS = 3_600_000;
export const CALIBRATION_PROBE_OFFSETS_MS = Object.freeze([23 * HOUR_MS + 30 * 60_000, 24 * HOUR_MS - 60_000]);
export const CALIBRATION_HORIZON_MS = 24 * HOUR_MS;

const marketKey = (launch) => [launch.chain, launch.venue, launch.asset].join("|");
// Exact non-negative integer amount in the feed.jsonl contract (safe integer or decimal string; never a float).
const digits = (value, label) => {
  if (typeof value === "bigint" && value >= 0n) return String(value);
  if (typeof value === "string" && /^(?:0|[1-9]\d{0,39})$/.test(value)) return value;
  if (Number.isSafeInteger(value) && value >= 0) return value;
  throw new Error(`Invalid probe ${label}`);
};

export class DeadAt24hProbeScheduler {
  constructor({ offsetsMs = CALIBRATION_PROBE_OFFSETS_MS, maxTracked = 50_000, decisionFloorMs = () => 0 } = {}) {
    this.offsetsMs = offsetsMs.map((ms) => counter(ms, "probe offset"));
    if (this.offsetsMs.some((ms) => ms > CALIBRATION_HORIZON_MS)) throw new RangeError("probe offsets must fall inside the 24 h horizon");
    this.maxTracked = counter(maxTracked, "maxTracked");
    this.decisionFloorMs = decisionFloorMs;
    // market key -> launch; kept after its probes ran so a later frame never re-tracks it (bounded, oldest evicted)
    this._tracked = new Map();
    this._queue = []; // { dueMs, key, index }, sorted by dueMs
    this._busy = false;
    this.stats = { tracked: 0, evicted: 0, attempted: 0, emitted: 0, failed: 0, lastError: null };
  }

  /** Track a launch the relay just emitted. Probe frames and already-tracked markets are ignored. */
  track(launch, frame = null) {
    if (frame?.calibrationProbe) return false;
    const key = marketKey(launch);
    if (this._tracked.has(key)) return false;
    if (this._tracked.size >= this.maxTracked) {
      const [oldest] = this._tracked.keys();
      this._tracked.delete(oldest);
      this._queue = this._queue.filter((item) => item.key !== oldest);
      this.stats.evicted++;
    }
    this._tracked.set(key, launch);
    this.stats.tracked++;
    const t0 = counter(launch.at.ms, "launch ms");
    this.offsetsMs.forEach((offset, index) => {
      const item = { dueMs: t0 + offset, key, index };
      let at = this._queue.length;
      while (at > 0 && this._queue[at - 1].dueMs > item.dueMs) at--;
      this._queue.splice(at, 0, item);
    });
    return true;
  }

  pending() {
    return this._queue.length;
  }

  /** Build the relay frame for one probe answer (receipt-clock stamps; exact integer amounts only). */
  frameFor(launch, item, answer, provider = "helius-laserstream") {
    const receivedMs = counter(answer?.receivedMs, "probe receivedMs");
    if (receivedMs < item.dueMs) throw new Error("Probe receipt precedes its due time");
    const at = { slot: counter(answer.slot, "probe slot"), ms: receivedMs, index: 0 };
    const tag = createHash("sha256").update(item.key).digest("hex").slice(0, 16);
    const balances = answer.holders?.balances;
    if (!Array.isArray(balances) || balances.some((row) => !Array.isArray(row) || row.length !== 2 || typeof row[0] !== "string")) {
      throw new Error("Invalid probe holder balances");
    }
    const floor = Number(this.decisionFloorMs()) || 0;
    return {
      provider,
      launch,
      decision: { slot: at.slot, ms: Math.max(receivedMs, floor), index: 0 },
      events: [
        { kind: "liquidity", ref: `probe24h-${item.index}-liq-${tag}`, at, seen: at,
          fdvLamports: digits(answer.liquidity?.fdvLamports, "fdvLamports"),
          realLamports: digits(answer.liquidity?.realLamports, "realLamports") },
        { kind: "holders", ref: `probe24h-${item.index}-holders-${tag}`, at, seen: at,
          balances: balances.map(([wallet, qty]) => [wallet, digits(qty, "holder balance")]),
          excluded: [...(answer.holders.excluded ?? [])] },
      ],
      complete: false,
      calibrationProbe: { rule: DEAD_AT_24H_RULE, dueMs: item.dueMs, probeIndex: item.index },
    };
  }

  /**
   * Run every probe due at `nowMs`: `probePool({ launch, dueMs, rule })` (read-only) answers
   * `{ slot, receivedMs, liquidity: { fdvLamports, realLamports }, holders: { balances, excluded } }` and `ingest`
   * (the relay's `ingestMemeFrame`) validates and appends the frame. A failed probe is counted, never retried: the
   * second probe is the backup. Calls do not overlap.
   */
  async runDue({ nowMs, probePool, ingest, provider = "helius-laserstream" }) {
    if (this._busy) return { attempted: 0, emitted: 0, failures: [], skipped: "busy" };
    this._busy = true;
    const failures = [];
    let attempted = 0;
    let emitted = 0;
    try {
      while (this._queue.length && this._queue[0].dueMs <= nowMs) {
        const item = this._queue.shift();
        const launch = this._tracked.get(item.key);
        if (!launch) continue;
        attempted++;
        try {
          const answer = await probePool({ launch, dueMs: item.dueMs, rule: DEAD_AT_24H_RULE });
          const res = ingest(this.frameFor(launch, item, answer, provider));
          if (!res?.ok) throw new Error(res?.reason ?? "probe frame rejected");
          emitted++;
        } catch (error) {
          failures.push({ key: item.key, dueMs: item.dueMs, reason: String(error?.message ?? error).slice(0, 160) });
        }
      }
    } finally {
      this._busy = false;
    }
    this.stats.attempted += attempted;
    this.stats.emitted += emitted;
    this.stats.failed += failures.length;
    if (failures.length) this.stats.lastError = failures.at(-1).reason;
    return { attempted, emitted, failures };
  }

  getStats() {
    return { rule: DEAD_AT_24H_RULE, offsetsMs: this.offsetsMs, pending: this._queue.length, trackedMarkets: this._tracked.size, ...this.stats };
  }
}
