/**
 * Wave 61 B10 (Lane B): keepers_evm/soak_metrics.mjs, the shared `apex.soak_metrics.v1` running-totals block every
 * non-sealed Stage 1 sleeve embeds in its status file. Offline: temp dirs only, no network, no keys.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, it } from "node:test";

import {
  LOOP_HEARTBEAT_SCHEMA,
  MAX_ERROR_CLASS_LEN,
  REDACTED_ERROR_CLASS,
  SOAK_LATENCY_WINDOW,
  SOAK_MAX_ERROR_CLASSES,
  SOAK_METRICS_SCHEMA,
  SoakMetrics,
  createLoopHeartbeat,
  createThrottledJsonWriter,
  decimalToMicro,
  errorClass,
  looksSecret,
  writeJsonAtomic,
} from "../../soak_metrics.mjs";

const clock = (start = 1_800_000_000_000) => {
  const c = { t: start };
  c.now = () => c.t;
  return c;
};
const tmp = (t) => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "apex-soak-"));
  t.after(() => fs.rmSync(d, { recursive: true, force: true }));
  return d;
};

describe("soakMetrics block schema", () => {
  it("emits every field the soak reads, with integer counters and string money", () => {
    const c = clock();
    const m = new SoakMetrics({ nowFn: c.now });
    c.t += 5_000;
    m.recordCycle({ latencyMs: 12.5, opportunities: 2, profit: { usd: "1.25" }, rpcOk: true, rpcCalls: 3 });
    const b = m.snapshot({ force: true });
    assert.equal(b.schema, SOAK_METRICS_SCHEMA);
    assert.equal(b.schema, "apex.soak_metrics.v1");
    for (const k of ["sinceMs", "asOfMs", "uptimeMs", "cyclesTotal", "cyclesWithOpportunityTotal", "opportunitiesSeenTotal",
      "rpcCallsTotal", "rpcErrorsTotal", "errorsTotal", "metricsFaultsTotal"]) {
      assert.ok(Number.isSafeInteger(b[k]) && b[k] >= 0, k);
    }
    assert.equal(b.uptimeMs, 5_000);
    assert.equal(b.sinceMs, 1_800_000_000_000);
    assert.equal(b.cyclesTotal, 1);
    assert.equal(b.opportunitiesSeenTotal, 2);
    assert.equal(b.rpcCallsTotal, 3);
    assert.equal(typeof b.simulatedNetProfitUsdMicroTotal, "string");
    assert.equal(b.simulatedNetProfitUsdMicroTotal, "1250000");
    assert.equal(b.simulatedNetProfitUsdTotal, "1.250000");
    assert.deepEqual(b.rpc, { healthy: true, consecutiveErrors: 0, lastOkMs: c.t, lastErrorMs: null });
    assert.deepEqual(b.scanLatencyMs, { p50: 12.5, p95: 12.5, max: 12.5, samples: 1, window: SOAK_LATENCY_WINDOW });
    // JSON round trip is lossless (no BigInt, no NaN)
    assert.deepEqual(JSON.parse(JSON.stringify(b)), b);
  });

  it("an empty block is valid JSON with null latency, zero totals", () => {
    const b = new SoakMetrics().snapshot();
    assert.equal(b.cyclesTotal, 0);
    assert.equal(b.simulatedNetProfitUsdMicroTotal, "0");
    assert.equal(b.scanLatencyMs.p95, null);
    assert.equal(b.rpc.healthy, null);
    assert.deepEqual(b.simulatedNetProfitBaseUnitsTotal, {});
  });
});

describe("exact decimal profit totals", () => {
  it("sums decimal strings and float-shaped numbers exactly (no 0.30000000000000004)", () => {
    const m = new SoakMetrics();
    for (let i = 0; i < 3; i++) m.recordCycle({ profit: { usd: 0.1 } });
    m.recordCycle({ profit: [{ usd: "0.2" }, { usd: "1e-6" }] });
    assert.equal(m.snapshot({ force: true }).simulatedNetProfitUsdMicroTotal, "500001");
  });

  it("accepts USD micros and WAD BigInts and native base units, beyond 2^53", () => {
    const m = new SoakMetrics();
    const big = 2n ** 70n;
    m.recordCycle({ profit: [{ usdMicro: big }, { usdWad: 3n * 10n ** 18n }, { baseUnits: big, unit: "lamports" }] });
    m.recordCycle({ profit: { baseUnits: 5n, unit: "lamports" } });
    const b = m.snapshot({ force: true });
    assert.equal(b.simulatedNetProfitUsdMicroTotal, (big + 3_000_000n).toString());
    assert.deepEqual(b.simulatedNetProfitBaseUnitsTotal, { lamports: (big + 5n).toString() });
  });

  it("floors toward -inf below one micro and handles negatives", () => {
    assert.equal(decimalToMicro("1.0000009"), 1_000_000n);
    assert.equal(decimalToMicro("-1.0000001"), -1_000_001n);
    assert.equal(decimalToMicro("-0.5"), -500_000n);
    assert.equal(decimalToMicro("12"), 12_000_000n);
    assert.equal(decimalToMicro(".5"), 500_000n);
    assert.equal(decimalToMicro(1e21), 10n ** 27n);
    assert.equal(decimalToMicro(5n), 5_000_000n);
  });

  it("rejects NaN, Infinity, junk and huge exponents; the fault is counted, never thrown", () => {
    for (const bad of [NaN, Infinity, -Infinity, "abc", "", ".", "1e999", "0x10", null, {}]) {
      assert.equal(decimalToMicro(bad), null, String(bad));
    }
    const m = new SoakMetrics();
    m.recordCycle({ profit: [{ usd: NaN }, { usd: "1" }] });
    const b = m.snapshot({ force: true });
    assert.equal(b.simulatedNetProfitUsdMicroTotal, "1000000");
    assert.equal(b.metricsFaultsTotal, 1);
  });
});

describe("counters, errors and latency", () => {
  it("counts opportunity cycles, RPC health transitions and error classes", () => {
    const c = clock();
    const m = new SoakMetrics({ nowFn: c.now });
    m.recordCycle({ opportunities: 0, rpcOk: true });
    c.t += 1;
    m.recordCycle({ opportunities: 4, rpcOk: false, errors: ["RPC_HEAD_ERROR"] });
    c.t += 1;
    m.recordCycle({ rpcOk: false, errors: [Object.assign(new Error("https://secret.example/key=abc"), { code: "ETIMEDOUT" })] });
    m.recordCycle({ rpcOk: null }); // no RPC used: not counted
    const b = m.snapshot({ force: true });
    assert.equal(b.cyclesTotal, 4);
    assert.equal(b.cyclesWithOpportunityTotal, 1);
    assert.equal(b.opportunitiesSeenTotal, 4);
    assert.equal(b.rpcCallsTotal, 3);
    assert.equal(b.rpcErrorsTotal, 2);
    assert.equal(b.rpc.healthy, false);
    assert.equal(b.rpc.consecutiveErrors, 2);
    assert.deepEqual(b.errorsByClass, { RPC_HEAD_ERROR: 1, ETIMEDOUT: 1 });
    assert.equal(b.errorsTotal, 2);
    assert.doesNotMatch(JSON.stringify(b), /secret|https/);
  });

  it("caps distinct error classes and sanitises names", () => {
    const m = new SoakMetrics();
    for (let i = 0; i < SOAK_MAX_ERROR_CLASSES + 5; i++) m.recordError(`E${i}`);
    m.recordError("bad name/with spaces");
    const b = m.snapshot({ force: true });
    assert.equal(Object.keys(b.errorsByClass).length, SOAK_MAX_ERROR_CLASSES + 1);
    assert.equal(b.errorsByClass.other, 6);
    assert.equal(b.errorsTotal, SOAK_MAX_ERROR_CLASSES + 6);
    assert.equal(errorClass("bad name/with spaces"), "bad_name_with_spaces");
    assert.equal(errorClass({}), "Error");
  });

  it("errorClass never turns a URL, credential or token into a class", () => {
    const leaky = [
      "x_https://eth.g.alchemy.com/v2/KEY",
      "https://mainnet.helius-rpc.com/?api-key=abc",
      "wss://host/ws",
      "user:pass@rpc.example.com",
      "someone@example.com",
      "RPC_aB3dE5gH7jK9mN1pQ3sT5vX7z", // base64url-ish run (mixed case)
      "KEY_0123456789abcdef0123456789abcdef", // 32-hex Infura-style segment
      "6f9619ff-8b86-d011-b42d-00cf4fc964ff", // UUID-style key (Helius)
      "tok/aBcDeFgHiJ/kLmNoPqRsTuV", // pieces joined by sanitising still form a mixed-case run
      "E".repeat(MAX_ERROR_CLASS_LEN + 1),
    ];
    for (const raw of leaky) {
      assert.equal(errorClass(raw), REDACTED_ERROR_CLASS, raw);
      assert.equal(errorClass({ code: raw }), REDACTED_ERROR_CLASS, raw);
      assert.equal(looksSecret(raw), true, raw);
    }
    const err = Object.assign(new Error("boom https://eth.g.alchemy.com/v2/KEY"), { code: "x_https://eth.g.alchemy.com/v2/KEY" });
    const m = new SoakMetrics();
    m.recordError(err);
    m.recordCycle({ errors: ["https://rpc/abcdefghijklmnopqrstuvwxyz0123"] });
    const b = m.snapshot({ force: true });
    assert.deepEqual(b.errorsByClass, { [REDACTED_ERROR_CLASS]: 2 });
    assert.doesNotMatch(JSON.stringify(b), /alchemy|https|KEY|abcdefghij/);
  });

  it("errorClass redacts keys split by dots, colons or into short single-case words (review #538)", () => {
    for (const raw of [
      "aB3dE5gH7jK9mN1pQ3s.T5vX7zQwErTyUiOp", // mixed case split by a dot
      "4Nd1mBQtrMJVYVfKf2P.Jy9NZUZdTAsp7D4xWLs.4gDB4T", // base58 Solana key split by dots
      "6f9619ff.8b86.d011.b42d.00cf4fc964ff", // dotted UUID
      "aB3dE5gH7jK9:aB3dE5gH7jK9:aB3dE5gH7jK9", // colon-split mixed case
      "0123456789abcdef_0123456789abcdef", // 32-hex split into two single-case 16-char words
      "0123456789ABCDEF_0123456789ABCDEF",
    ]) {
      assert.equal(errorClass(raw), REDACTED_ERROR_CLASS, raw);
      assert.equal(looksSecret(raw), true, raw);
    }
    let calls = 0; // a stateful toString shows one value to the check and another to the output: stringified once
    const sneaky = { toString: () => (calls++ === 0 ? "SAFE" : "x_https://eth.g.alchemy.com/v2/KEY") };
    assert.doesNotMatch(errorClass({ code: sneaky }), /https|alchemy|KEY/);
  });

  it("errorClass keeps plain codes, names and bot labels", () => {
    for (const ok of [
      "ECONNREFUSED", "ERR_SOCKET_CONNECTION_TIMEOUT", "UND_ERR_CONNECT_TIMEOUT", "TELEMETRY_WRITE_FAILED",
      "RPC_PROBE_UNAVAILABLE", "erc4626_donation_SCAN_FAILED", "liquidation_keeper_error", "TypeError", "-32000",
      "E".repeat(MAX_ERROR_CLASS_LEN - 50),
    ]) {
      assert.equal(errorClass(ok), ok, ok);
      assert.equal(looksSecret(ok), false, ok);
    }
    assert.equal(errorClass({ code: -32603 }), "-32603");
    assert.equal(errorClass(new TypeError("x https://k")), "TypeError");
    assert.equal(errorClass(null, "WRITE_FAILED"), "WRITE_FAILED");
    assert.equal(errorClass(""), "Error");
  });

  it("p50 / p95 are nearest-rank over a rolling window", () => {
    const m = new SoakMetrics({ window: 100 });
    for (let i = 1; i <= 100; i++) m.recordCycle({ latencyMs: i });
    let l = m.snapshot({ force: true }).scanLatencyMs;
    assert.deepEqual([l.p50, l.p95, l.max, l.samples], [50, 95, 100, 100]);
    for (let i = 0; i < 100; i++) m.recordCycle({ latencyMs: 1000 }); // the old samples roll out
    l = m.snapshot({ force: true }).scanLatencyMs;
    assert.deepEqual([l.p50, l.p95, l.samples], [1000, 1000, 100]);
  });
});

describe("throttle and never-throw", () => {
  it("snapshot is cached for snapshotMinMs unless forced", () => {
    const c = clock();
    const m = new SoakMetrics({ nowFn: c.now, snapshotMinMs: 1_000 });
    const a = m.snapshot();
    m.recordCycle({ opportunities: 1 });
    c.t += 999;
    assert.equal(m.snapshot(), a);
    assert.equal(m.snapshot().cyclesTotal, 0);
    c.t += 1;
    assert.equal(m.snapshot().cyclesTotal, 1);
    m.recordCycle({});
    assert.equal(m.snapshot({ force: true }).cyclesTotal, 2);
    assert.ok(Object.isFrozen(m.snapshot()));
  });

  it("hostile inputs and a throwing clock never raise into the caller", () => {
    const m = new SoakMetrics({ nowFn: () => { throw new Error("clock"); } });
    const hostile = { get opportunities() { throw new Error("boom"); } };
    assert.doesNotThrow(() => m.recordCycle(hostile));
    assert.doesNotThrow(() => m.recordCycle(null));
    assert.doesNotThrow(() => m.recordCycle({ profit: [{ usdWad: "not-bigint" }, 7, null], errors: "x", latencyMs: -1 }));
    assert.doesNotThrow(() => m.recordError(undefined));
    const b = m.snapshot({ force: true });
    assert.equal(b.schema, SOAK_METRICS_SCHEMA);
    assert.ok(b.metricsFaultsTotal >= 1);
  });
});

describe("throttled atomic writer", () => {
  it("writes atomically, throttles, and leaves no temp file", (t) => {
    const dir = tmp(t);
    const file = path.join(dir, "keeper_status.json");
    const c = clock();
    const w = createThrottledJsonWriter({ filePath: file, minIntervalMs: 15_000, nowFn: c.now });
    assert.equal(w.due(), true);
    assert.deepEqual(w.write({ a: 1 }), { written: true, failed: false });
    assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), { a: 1 });
    c.t += 14_999;
    assert.equal(w.due(), false);
    assert.deepEqual(w.write({ a: 2 }), { written: false, failed: false });
    assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), { a: 1 });
    c.t += 1;
    assert.deepEqual(w.write({ a: 3 }), { written: true, failed: false });
    assert.deepEqual(w.write({ a: 4 }, { force: true }), { written: true, failed: false });
    assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), { a: 4 });
    assert.deepEqual(fs.readdirSync(dir), ["keeper_status.json"]);
    const s = w.stats();
    assert.equal(s.writesTotal, 3);
    assert.equal(s.skippedTotal, 1);
    assert.equal(s.failuresTotal, 0);
  });

  it("a failed write is counted and returned, never thrown, and the old file and no temp remain", (t) => {
    const dir = tmp(t);
    const file = path.join(dir, "keeper_status.json");
    writeJsonAtomic(file, { old: true });
    const failing = { ...fs, renameSync: () => { throw Object.assign(new Error("disk full"), { code: "ENOSPC" }); } };
    const w = createThrottledJsonWriter({ filePath: file, minIntervalMs: 0, fsImpl: failing });
    let r;
    assert.doesNotThrow(() => { r = w.write({ new: true }); });
    assert.deepEqual(r, { written: false, failed: true });
    assert.equal(w.stats().failuresTotal, 1);
    assert.equal(w.stats().lastFailureClass, "ENOSPC");
    assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), { old: true });
    assert.deepEqual(fs.readdirSync(dir), ["keeper_status.json"]);
    const throwingSerialize = createThrottledJsonWriter({ filePath: file, serialize: () => { throw new TypeError("bigint"); } });
    assert.deepEqual(throwingSerialize.write({}), { written: false, failed: true });
  });

  it("writeJsonAtomic uses a caller serialiser byte for byte", (t) => {
    const file = path.join(tmp(t), "s.json");
    writeJsonAtomic(file, '{"x":"1"}\n');
    assert.equal(fs.readFileSync(file, "utf8"), '{"x":"1"}\n');
  });
});

describe("main-loop heartbeat", () => {
  it("the loop counter advances and heartbeat_ms is the last loop iteration", () => {
    const hb = createLoopHeartbeat({ maxLoopGapMs: 60_000 });
    hb.beat(1_000);
    hb.beat(2_000);
    const b = hb.block(2_500);
    assert.equal(b.loop.iterations, 2);
    assert.equal(b.heartbeat_ms, 2_000);
    assert.equal(b.loop.lastLoopMs, 2_000);
    assert.equal(b.loop.writtenMs, 2_500);
    assert.equal(b.loop.schema, LOOP_HEARTBEAT_SCHEMA);
    assert.equal(b.loop.schema, "apex.loop_heartbeat.v2");
    assert.equal("alive" in b.loop, false, "liveness is the reader's call: now - heartbeat_ms");
  });

  it("no writer-side liveness flag: beat and write in one iteration share nowMs, so it could only ever say true", () => {
    const hb = createLoopHeartbeat({ maxLoopGapMs: 60_000 });
    hb.beat(10_000);
    const b = hb.block(10_000);
    assert.deepEqual(Object.keys(b.loop).sort(), ["iterations", "lastLoopMs", "maxLoopGapMs", "schema", "writtenMs"]);
    assert.equal(b.heartbeat_ms, 10_000);
    // what a reader does: its own clock minus the stamp, against its own threshold
    const readerAlive = (nowMs, threshold) => b.heartbeat_ms !== null && nowMs - b.heartbeat_ms >= 0 && nowMs - b.heartbeat_ms <= threshold;
    assert.equal(readerAlive(10_000 + 45_000, 45_000), true);
    assert.equal(readerAlive(10_000 + 45_001, 45_000), false);
  });

  it("writer-only liveness is never reported as a live loop", () => {
    const hb = createLoopHeartbeat({ maxLoopGapMs: 60_000 });
    let b = hb.block(5_000); // a writer that runs before the loop ever iterated
    assert.equal(b.heartbeat_ms, null);
    assert.equal(b.loop.iterations, 0);
    hb.beat(10_000);
    b = hb.block(10_000 + 60_001); // the writer keeps going, the loop stopped
    assert.equal(b.heartbeat_ms, 10_000, "stamp stays at the last loop iteration, not the write time");
    assert.equal(b.loop.iterations, 1);
    assert.equal(b.loop.writtenMs, 70_001);
    assert.equal("alive" in b.loop, false);
  });
});
