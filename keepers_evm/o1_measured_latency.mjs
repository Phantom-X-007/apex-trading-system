/**
 * Wave 62 B16 (Lane B, W61_LIQ_LANE_B_GAPS B2) - measured latency export for the O1 realized-liquidation shadow log.
 *
 * `apex/liq_desk/o1_liquidation_shadow_log.py` scores "would our tx have landed first" with ASSUMED inputs unless it is
 * given `--latency-overrides <file>`: a JSON object whose `head_lag_ms` / `submit_ms` / `detect_ms` keys (int ms, 0..600000)
 * it relabels MEASURED_EXTERNAL; every other key is ignored. This module keeps one such file per chain, filled only from
 * what a bot on this machine actually timed. Observation only: it never signs, sends, reads keys or arming flags, and a
 * fault here is counted and returned, never raised into a scan path.
 *
 * Proxy keys (`detect_ms_proxy_scan`) are recorded the same way but are NOT O1 override keys, so O1 never reads them:
 * an idle whole-scan wall time (usually one multicall eth_call) is not O1's "health check + bundle build" and would
 * understate our detect time (biasing O1 toward WOULD_LAND_FIRST). They are kept for provenance and dashboards only.
 *
 * File (`apex.o1_measured_latency.v1`), e.g. state/paper/keepers_evm/o1_measured_latency_ethereum.json:
 *   schema, chain, asOfMs / asOfUtc (PC wall clock of the last write), statistic, maxSampleAgeMs, minSamples
 *   (a reader must treat the whole file as stale once now - asOfMs > maxSampleAgeMs: a dead writer stops refreshing it)
 *   measurements.<key>  {samples: [[wallMs, ms], ...] (last WINDOW, none older than maxSampleAgeMs), count, p50, p90, max,
 *                        source: "MEASURED_LOCAL_MONOTONIC", clock: "process.hrtime.bigint", what}
 *   <key>               int ms = ceil(p90, nearest rank) - present ONLY with >= minSamples fresh samples; this top-level
 *                        key is what O1 reads. Too few or only stale samples -> the key is absent and O1 stays ASSUMED.
 * Durations are single-clock (monotonic) intervals, so no cross-clock subtraction happens here. p90 is the conservative
 * side for a "would we have landed first" question (a slower us can only lose more often).
 */
import fs from "node:fs";
import path from "node:path";

export const O1_LATENCY_SCHEMA = "apex.o1_measured_latency.v1";
export const O1_LATENCY_WINDOW = 256;
export const O1_LATENCY_MIN_SAMPLES = 8;
export const O1_LATENCY_MAX_SAMPLE_AGE_MS = 6 * 60 * 60 * 1000;
export const O1_LATENCY_MAX_MS = 600_000; // O1's accepted override range
/** The O1 override keys a bot can measure itself. builder_cutoff_ms is the builder's, never ours. */
export const O1_MEASURABLE_KEYS = Object.freeze(["head_lag_ms", "submit_ms", "detect_ms"]);
/** Locally recorded proxies that O1 must never read as its own inputs (not in its override key set). */
export const O1_PROXY_KEYS = Object.freeze(["detect_ms_proxy_scan"]);
const RECORDED_KEYS = Object.freeze([...O1_MEASURABLE_KEYS, ...O1_PROXY_KEYS]);
const CHAIN_RE = /^[a-z][a-z0-9_]{1,31}$/;

const nearestRank = (sorted, pct) => sorted[Math.min(sorted.length - 1, Math.max(0, Math.ceil((pct / 100) * sorted.length) - 1))];

export function o1LatencyPath(dir, chain) {
  if (!CHAIN_RE.test(String(chain))) throw new RangeError(`invalid chain: ${String(chain)}`);
  return path.join(dir, `o1_measured_latency_${chain}.json`);
}

function validSample(s, nowMs, maxAgeMs) {
  return Array.isArray(s) && s.length === 2 && Number.isInteger(s[0]) && Number.isFinite(s[1]) && s[1] >= 0 &&
    s[1] <= O1_LATENCY_MAX_MS && s[0] <= nowMs + 60_000 && nowMs - s[0] <= maxAgeMs;
}

/**
 * Pure: the next document from the previous one (or null) plus this cycle's timings `add` = {key: [{ms, what}]}.
 * A previous document with another schema/chain, or any malformed sample, is dropped whole (fresh start, `reset` says why).
 */
export function buildO1LatencyDoc(prev, { chain, nowMs, add = {}, window = O1_LATENCY_WINDOW, minSamples = O1_LATENCY_MIN_SAMPLES,
  maxAgeMs = O1_LATENCY_MAX_SAMPLE_AGE_MS } = {}) {
  if (!CHAIN_RE.test(String(chain))) throw new RangeError(`invalid chain: ${String(chain)}`);
  if (!Number.isInteger(nowMs) || nowMs <= 0) throw new RangeError("nowMs must be a positive integer");
  let reset = null;
  let prevMeas = {};
  if (prev !== null && prev !== undefined) {
    if (typeof prev !== "object" || prev.schema !== O1_LATENCY_SCHEMA || prev.chain !== chain ||
        typeof prev.measurements !== "object" || prev.measurements === null) {
      reset = "PREVIOUS_FILE_INVALID";
    } else {
      prevMeas = prev.measurements;
    }
  }
  const doc = {
    schema: O1_LATENCY_SCHEMA, chain, asOfMs: nowMs, asOfUtc: new Date(nowMs).toISOString(),
    statistic: "p90_nearest_rank_ceil_ms", maxSampleAgeMs: maxAgeMs, minSamples, measurements: {}, rejected: 0,
    ...(reset ? { reset } : {}),
  };
  for (const key of RECORDED_KEYS) {
    const old = prevMeas[key];
    let samples = [];
    if (old !== undefined) {
      const raw = old?.samples;
      if (!Array.isArray(raw) || raw.some((s) => !Array.isArray(s) || s.length !== 2 || !Number.isInteger(s[0]) || !Number.isFinite(s[1]))) {
        doc.reset = "PREVIOUS_SAMPLES_INVALID";
      } else {
        samples = raw.filter((s) => validSample(s, nowMs, maxAgeMs));
      }
    }
    let what = typeof old?.what === "string" ? old.what : null;
    for (const item of add[key] || []) {
      const ms = item?.ms;
      if (typeof ms === "number" && Number.isFinite(ms) && ms >= 0 && ms <= O1_LATENCY_MAX_MS) {
        samples.push([nowMs, Math.round(ms * 1000) / 1000]);
        if (typeof item.what === "string") what = item.what.slice(0, 160);
      } else {
        doc.rejected += 1;
      }
    }
    samples = samples.slice(-window);
    if (samples.length === 0) continue;
    const sorted = samples.map((s) => s[1]).sort((a, b) => a - b);
    const p90 = Math.ceil(nearestRank(sorted, 90));
    doc.measurements[key] = {
      samples, count: samples.length, p50: nearestRank(sorted, 50), p90, max: sorted[sorted.length - 1],
      source: "MEASURED_LOCAL_MONOTONIC", clock: "process.hrtime.bigint", what,
    };
    if (samples.length >= minSamples) doc[key] = p90; // O1 keys: the `--latency-overrides` value; proxy keys: info only
  }
  for (const k of Object.keys(add)) if (!RECORDED_KEYS.includes(k)) doc.rejected += (add[k] || []).length;
  return doc;
}

/**
 * I/O shell: read, update, atomic tmp+rename write. Never throws; returns {ok, doc?, error?}. A failed write or rename
 * removes its own tmp file (best effort), so a full disk or a locked target never leaves `*.tmp` litter behind.
 */
export function updateO1LatencyFile(filePath, { chain, nowMs, add, fsImpl = fs, ...opts } = {}) {
  let tmp = null;
  try {
    let prev = null;
    try {
      prev = JSON.parse(fsImpl.readFileSync(filePath, "utf8"));
    } catch (err) {
      if (err?.code !== "ENOENT") prev = { schema: "UNREADABLE" };
    }
    const doc = buildO1LatencyDoc(prev, { chain, nowMs, add, ...opts });
    fsImpl.mkdirSync(path.dirname(filePath), { recursive: true });
    tmp = `${filePath}.${process.pid}.${Date.now()}.tmp`;
    fsImpl.writeFileSync(tmp, `${JSON.stringify(doc, null, 1)}\n`, "utf8");
    fsImpl.renameSync(tmp, filePath);
    return { ok: true, doc };
  } catch (err) {
    if (tmp !== null) {
      try {
        fsImpl.unlinkSync(tmp);
      } catch {
        // ENOENT (the write never created it) or a second fault: nothing more to do, the error below is what counts.
      }
    }
    return { ok: false, error: String(err?.name || "Error") };
  }
}

/** Starts a monotonic timer; the returned function gives elapsed ms (float). */
export function startMonotonicTimer(clockNs = () => process.hrtime.bigint()) {
  const t0 = clockNs();
  return () => Number(clockNs() - t0) / 1e6;
}
