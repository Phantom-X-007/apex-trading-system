// W62 B16 (Lane B, W61_LIQ_LANE_B_GAPS B2): measured latency export for the O1 shadow log.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  O1_LATENCY_MAX_SAMPLE_AGE_MS,
  O1_LATENCY_MIN_SAMPLES,
  O1_LATENCY_SCHEMA,
  O1_MEASURABLE_KEYS,
  O1_PROXY_KEYS,
  buildO1LatencyDoc,
  o1LatencyPath,
  startMonotonicTimer,
  updateO1LatencyFile,
} from "../../o1_measured_latency.mjs";
import { recordO1ScanLatency } from "../../keeper_runner.mjs";

const T0 = 1_764_806_400_000;
const add = (...ms) => ({ detect_ms: ms.map((v) => ({ ms: v, what: "unit" })) });

test("below the minimum sample count no top-level key is written, so O1 keeps its ASSUMED figure", () => {
  const doc = buildO1LatencyDoc(null, { chain: "ethereum", nowMs: T0, add: add(10, 20, 30) });
  assert.equal(doc.schema, O1_LATENCY_SCHEMA);
  assert.equal(doc.measurements.detect_ms.count, 3);
  assert.equal("detect_ms" in doc, false);
  assert.equal(doc.measurements.detect_ms.source, "MEASURED_LOCAL_MONOTONIC");
});

test("with enough samples the O1 key is the integer ceil of the nearest-rank p90", () => {
  const ms = [5.2, 7, 9, 11, 13, 15, 17, 19, 21, 120.4];
  const doc = buildO1LatencyDoc(null, { chain: "ethereum", nowMs: T0, add: add(...ms) });
  assert.ok(ms.length >= O1_LATENCY_MIN_SAMPLES);
  assert.equal(doc.detect_ms, 21);
  assert.equal(Number.isInteger(doc.detect_ms), true);
  assert.equal(doc.measurements.detect_ms.max, 120.4);
});

test("bad timings and unmeasurable keys are rejected and counted, never stored", () => {
  const doc = buildO1LatencyDoc(null, {
    chain: "base", nowMs: T0,
    add: { detect_ms: [{ ms: -1 }, { ms: Number.NaN }, { ms: Infinity }, { ms: 600_001 }, { ms: "5" }, { ms: 4 }], builder_cutoff_ms: [{ ms: 5 }] },
  });
  assert.equal(doc.rejected, 6);
  assert.equal(doc.measurements.detect_ms.count, 1);
  assert.equal("builder_cutoff_ms" in doc, false);
});

test("stale samples expire, so a measured figure cannot outlive its window", () => {
  const first = buildO1LatencyDoc(null, { chain: "ethereum", nowMs: T0, add: add(...Array(10).fill(50)) });
  assert.equal(first.detect_ms, 50);
  const later = buildO1LatencyDoc(first, { chain: "ethereum", nowMs: T0 + first.maxSampleAgeMs + 1 });
  assert.equal("detect_ms" in later, false);
  assert.equal(later.measurements.detect_ms, undefined);
});

test("a previous file for another chain or with malformed samples is dropped whole", () => {
  const eth = buildO1LatencyDoc(null, { chain: "ethereum", nowMs: T0, add: add(...Array(10).fill(50)) });
  const wrongChain = buildO1LatencyDoc(eth, { chain: "base", nowMs: T0 + 1, add: add(7) });
  assert.equal(wrongChain.reset, "PREVIOUS_FILE_INVALID");
  assert.equal(wrongChain.measurements.detect_ms.count, 1);
  const bad = structuredClone(eth);
  bad.measurements.detect_ms.samples.push(["x", 1]);
  const fresh = buildO1LatencyDoc(bad, { chain: "ethereum", nowMs: T0 + 1, add: add(7) });
  assert.equal(fresh.reset, "PREVIOUS_SAMPLES_INVALID");
  assert.equal(fresh.measurements.detect_ms.count, 1);
});

test("the window keeps only the newest samples", () => {
  let doc = null;
  for (let i = 0; i < 12; i++) doc = buildO1LatencyDoc(doc, { chain: "ethereum", nowMs: T0 + i, add: add(i), window: 5 });
  assert.deepEqual(doc.measurements.detect_ms.samples.map((s) => s[1]), [7, 8, 9, 10, 11]);
});

test("invalid chain names cannot steer the file path", () => {
  assert.throws(() => o1LatencyPath("/tmp", "../x"), RangeError);
  assert.throws(() => buildO1LatencyDoc(null, { chain: "ETH", nowMs: T0 }), RangeError);
});

test("the file shell is atomic, recovers from a corrupt file, and never throws", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-o1lat-"));
  try {
    const fp = o1LatencyPath(dir, "ethereum");
    fs.writeFileSync(fp, "{not json", "utf8");
    const res = updateO1LatencyFile(fp, { chain: "ethereum", nowMs: T0, add: add(3) });
    assert.equal(res.ok, true);
    assert.equal(res.doc.reset, "PREVIOUS_FILE_INVALID");
    assert.deepEqual(fs.readdirSync(dir), ["o1_measured_latency_ethereum.json"]);
    const failing = { ...fs, writeFileSync: () => { throw Object.assign(new Error("EACCES /secret/path"), { name: "Error" }); } };
    const res2 = updateO1LatencyFile(fp, { chain: "ethereum", nowMs: T0, add: add(3), fsImpl: failing });
    assert.deepEqual(res2, { ok: false, error: "Error" });
    // Repeating the same update after a failed write leaves the last good file in place (no partial write).
    assert.equal(JSON.parse(fs.readFileSync(fp, "utf8")).measurements.detect_ms.count, 1);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("output is accepted by the O1 --latency-overrides contract (int ms in 0..600000 under the O1 key names)", () => {
  const doc = buildO1LatencyDoc(null, { chain: "ethereum", nowMs: T0, add: add(...Array(9).fill(123.2)) });
  const o1Keys = ["head_lag_ms", "submit_ms", "detect_ms", "builder_cutoff_ms"];
  const picked = Object.fromEntries(Object.entries(doc).filter(([k, v]) => o1Keys.includes(k) && Number.isInteger(v) && v >= 0 && v <= 600_000));
  assert.deepEqual(picked, { detect_ms: 124 });
});

test("recordO1ScanLatency maps keepers to chains and ignores unknown keepers", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-o1lat-"));
  try {
    const out = recordO1ScanLatency(dir, {
      sky_bark_redo: { ms: 40, simulated: true }, curve_pegkeeper_v2: 60, avantis_base: { ms: 12, simulated: false }, mystery: 1,
    }, T0);
    assert.deepEqual(Object.keys(out).sort(), ["base", "ethereum"]);
    assert.equal(out.ethereum.proxySamples, 2);
    assert.equal(out.ethereum.samples, 1, "only the scan that simulated a candidate feeds the O1 detect_ms");
    assert.equal(out.base.proxySamples, 1);
    assert.equal(out.base.samples, 0);
    assert.deepEqual(fs.readdirSync(dir).sort(), ["o1_measured_latency_base.json", "o1_measured_latency_ethereum.json"]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("P1-b: idle whole-scan wall time is a proxy key O1 never reads, however many samples there are", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-o1lat-"));
  try {
    for (let i = 0; i < 20; i++) recordO1ScanLatency(dir, { curve_pegkeeper_v2: { ms: 3, simulated: false } }, T0 + i);
    const doc = JSON.parse(fs.readFileSync(o1LatencyPath(dir, "ethereum"), "utf8"));
    assert.equal(doc.detect_ms_proxy_scan, 3);
    assert.equal("detect_ms" in doc, false, "O1 keeps ASSUMED: an idle multicall is not its health check + bundle build");
    assert.match(doc.measurements.detect_ms_proxy_scan.what, /proxy/);
    assert.deepEqual(O1_PROXY_KEYS.filter((k) => O1_MEASURABLE_KEYS.includes(k)), []);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("P1-b: the O1 detect_ms appears only from >= minSamples scans that simulated a candidate", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-o1lat-"));
  try {
    for (let i = 0; i < O1_LATENCY_MIN_SAMPLES - 1; i++) {
      recordO1ScanLatency(dir, { sky_bark_redo: { ms: 90, simulated: true }, curve_pegkeeper_v2: { ms: 2, simulated: false } }, T0 + i);
    }
    let doc = JSON.parse(fs.readFileSync(o1LatencyPath(dir, "ethereum"), "utf8"));
    assert.equal("detect_ms" in doc, false);
    recordO1ScanLatency(dir, { sky_bark_redo: { ms: 90, simulated: true } }, T0 + 100);
    doc = JSON.parse(fs.readFileSync(o1LatencyPath(dir, "ethereum"), "utf8"));
    assert.equal(doc.detect_ms, 90, "the fast idle pegkeeper scans do not drag the O1 figure down");
    assert.equal(doc.measurements.detect_ms.source, "MEASURED_LOCAL_MONOTONIC");
    assert.match(doc.measurements.detect_ms.what, /eth_estimateGas/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("P1-a: an empty cycle rewrites an existing file (samples expire) and creates no file for an idle chain", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-o1lat-"));
  try {
    for (let i = 0; i < 10; i++) recordO1ScanLatency(dir, { sky_bark_redo: { ms: 70, simulated: true } }, T0 + i);
    assert.equal(JSON.parse(fs.readFileSync(o1LatencyPath(dir, "ethereum"), "utf8")).detect_ms, 70);
    const later = T0 + O1_LATENCY_MAX_SAMPLE_AGE_MS + 100;
    const out = recordO1ScanLatency(dir, {}, later);
    const doc = JSON.parse(fs.readFileSync(o1LatencyPath(dir, "ethereum"), "utf8"));
    assert.equal(doc.asOfMs, later);
    assert.equal("detect_ms" in doc, false);
    assert.deepEqual(Object.keys(out), ["ethereum"]);
    assert.equal(fs.existsSync(o1LatencyPath(dir, "base")), false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("P2: a failed rename removes the tmp file and keeps the last good file", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-o1lat-"));
  try {
    const fp = o1LatencyPath(dir, "ethereum");
    assert.equal(updateO1LatencyFile(fp, { chain: "ethereum", nowMs: T0, add: add(3) }).ok, true);
    const failing = { ...fs, renameSync: () => { throw Object.assign(new Error("EPERM"), { name: "Error" }); } };
    const res = updateO1LatencyFile(fp, { chain: "ethereum", nowMs: T0 + 1, add: add(4), fsImpl: failing });
    assert.deepEqual(res, { ok: false, error: "Error" });
    assert.deepEqual(fs.readdirSync(dir), ["o1_measured_latency_ethereum.json"], "no *.tmp litter");
    assert.equal(JSON.parse(fs.readFileSync(fp, "utf8")).measurements.detect_ms.count, 1);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("the monotonic timer measures with an injected clock", () => {
  let t = 1_000_000n;
  const elapsed = startMonotonicTimer(() => t);
  t += 2_500_000n;
  assert.equal(elapsed(), 2.5);
});
