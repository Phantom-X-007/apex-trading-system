// OEV P6 round 5 (Codex REQUEST_CHANGES at 91e232b3): full external-input sweep of keepers_evm/atlas_svr_client.mjs.
// The table (atlas_svr_sweep_cases.mjs) feeds every external input — constructor options, every callback's return value /
// throw / rejection (head provider, clock, onAuction, onRefusal, fetch), every frame field, timers, JSONL / status file
// errors, WebSocket constructor / open / close / error / message events — with undefined / null / NaN / Infinity /
// negative / wrong type / huge / throwing / rejecting / never-resolving values.
// Required: a static config error refuses to start with a named error and zero sockets; every runtime input is a named
// refusal or a counted error and the client keeps running. Each row runs twice: in process (asserting the behaviour) and in
// a child process under --unhandled-rejections=strict (asserting exit code 0 and that it was still alive at stop()).
// Run: node --test keepers_evm/test/unit/oev_p6_atlas_svr_input_sweep.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { SWEEP_ROWS } from "./atlas_svr_sweep_cases.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CHILD = path.join(HERE, "atlas_svr_sweep_child.mjs");

test("R5 sweep table: unique rows covering every external-input group", () => {
  const names = SWEEP_ROWS.map((r) => r.name);
  assert.equal(new Set(names).size, names.length, "duplicate row names");
  const groups = new Set(SWEEP_ROWS.map((r) => r.group));
  for (const g of ["client option", "timer", "shadow option", "file I/O", "callback", "websocket", "frame", "result query", "native websocket"]) {
    assert.ok(groups.has(g), `group ${g} missing`);
  }
  const inputs = new Set(SWEEP_ROWS.map((r) => r.input));
  for (const i of ["headBlock()", "onAuction()", "onRefusal()", "now() at run time", "now() at start", "headBlock (static value)", "url", "WebSocketImpl",
    "constructor", "send", "close", "terminate", "open", "error", "events", "message event", "frame field", "JSONL", "status", "state dir", "stateDir",
    "KEEPER_ATLAS_SHADOW", "maxJsonlBytes", "statusEveryMs", "queryAtlasResult", "headBlock", "reconnectDelayMs", "closeGraceMs", "seenCap"]) {
    assert.ok(inputs.has(i), `input ${i} missing`);
  }
  console.log(`atlas input sweep: ${SWEEP_ROWS.length} rows, ${groups.size} groups, ${inputs.size} inputs`);
});

test("R5 sweep, in process: every row yields its named refusal / counted error and the client keeps running", async (t) => {
  for (const r of SWEEP_ROWS) {
    await t.test(r.name, async () => {
      const o = await r.run();
      try { r.check(o); } finally { o.stop(); }
    });
  }
});

const runChild = (args) => new Promise((resolve) => {
  execFile(process.execPath, args, { timeout: 30_000, windowsHide: true }, (err, stdout, stderr) => {
    resolve({ code: err ? (typeof err.code === "number" ? err.code : err.signal ?? err.code) : 0, stdout, stderr });
  });
});

test("R5 process level: the strict-rejection harness does catch an unhandled rejection (canary)", async () => {
  const r = await runChild(["--unhandled-rejections=strict", "--input-type=module", "-e", "Promise.reject(new Error('canary')); await new Promise((r) => setTimeout(r, 20)); console.log('STOPPED');"]);
  assert.notEqual(r.code, 0);
  assert.ok(!r.stdout.includes("STOPPED"));
});

test("R5 process level: every row in a child under --unhandled-rejections=strict exits 0 and is alive until stop()", async () => {
  const queue = [...SWEEP_ROWS];
  const failures = [];
  const worker = async () => {
    for (let r = queue.shift(); r; r = queue.shift()) {
      const res = await runChild(["--unhandled-rejections=strict", CHILD, r.name]);
      const alive = res.stdout.includes("BEFORE_STOP") && res.stdout.includes("STOPPED");
      if (res.code !== 0 || !alive) failures.push(`${r.name}: exit ${res.code}${alive ? "" : " (died before stop)"} ${res.stderr.split("\n").find((l) => /Error|rejection/i.test(l)) ?? ""}`.trim());
    }
  };
  await Promise.all(Array.from({ length: Math.max(2, Math.min(8, os.availableParallelism?.() ?? 4)) }, worker));
  assert.deepEqual(failures, [], `${failures.length} of ${SWEEP_ROWS.length} rows ended the process:\n${failures.join("\n")}`);
});
