// OEV P6 round 7 (rule C): runs the shadow with ONE hostile head adapter in its own process and prints the outcome.
// Usage: node [--unhandled-rejections=strict] atlas_svr_standalone_child.mjs <case> <main|library>
//   main:    runStandaloneShadow (the entry point used when atlas_svr_client.mjs is the process main): process-level
//            handlers count the fault in the status file and the logger keeps running (exit 0, a later auction is logged).
//   library: startAtlasShadow as a library consumer sees it: no process handlers are installed by this module.
// Prints LISTENERS_AT_IMPORT, ALIVE_AFTER_FAULT and RESULT {...}; the parent test asserts the exit code and the counters.
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { runStandaloneShadow, startAtlasShadow } from "../../atlas_svr_client.mjs";
import { ACK, FIX_NOW, baseAuction, fakeWs, tick } from "./atlas_svr_sweep_cases.mjs";

console.log(`LISTENERS_AT_IMPORT ${process.listenerCount("unhandledRejection")} ${process.listenerCount("uncaughtException")}`);

export const CASES = {
  // Codex R6 P2 #1 exactly: the adapter's then() fulfils, then 15 ms later fulfils AGAIN with a rejected promise.
  "codex-r6-1": () => ({ async then(resolve) { resolve(12n); await tick(15); resolve(Promise.reject(new Error("late"))); } }),
  // The adapter creates a rejection and drops it itself: no consumer of its return value can attach a handler.
  "adapter-drops-rejection": () => { Promise.resolve({ async then() { throw new Error("dropped by the adapter"); } }); return null; },
  // A native promise whose species lookup throws: Promise.prototype.then cannot attach a handler to it at all.
  "poisoned-species": () => {
    const p = Promise.reject(new Error("poisoned"));
    Object.defineProperty(p, "constructor", { get() { throw new Error("species"); } });
    return p;
  },
  // R10 (Codex R9 follow-up 3): a PRIMITIVE rejection the adapter drops. Strict mode reports it once as a wrapping
  // ERR_UNHANDLED_REJECTION uncaughtException, then re-emits the raw string: it must be counted once, not twice.
  "adapter-drops-primitive": () => { Promise.reject("primitive reason"); return null; },
  // The adapter schedules a throw on a timer of its own: an uncaught exception outside any client frame.
  "adapter-timer-throws": () => { setTimeout(() => { throw new Error("adapter threw later"); }, 1); return null; },
};

const [name, mode] = process.argv.slice(2);
if (!CASES[name] || !["main", "library"].includes(mode)) { console.error(`usage: <${Object.keys(CASES).join("|")}> <main|library>`); process.exit(3); }

const W = fakeWs();
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-standalone-"));
let hostile = true;
const opts = { env: { KEEPER_ATLAS_SHADOW: "1" }, now: () => FIX_NOW, stateDir: dir, WebSocketImpl: W, statusEveryMs: 20, reconnectDelayMs: 1, maxReconnectDelayMs: 2,
  headBlock: () => (hostile ? CASES[name]() : null) };
let stop;
if (mode === "main") stop = runStandaloneShadow(opts).stop;
else { const s = startAtlasShadow(opts); stop = () => s.close(); }
const sock = W.all[0];
sock.open(); sock.msg(ACK.raw);
sock.msg(baseAuction(1)); // the hostile adapter runs here
await tick(80); // late rejections, adapter timers and a few status writes
hostile = false;
sock.msg(baseAuction(2)); // still running: a later auction is logged
await tick(30);
console.log("ALIVE_AFTER_FAULT");
stop();
const status = JSON.parse(fs.readFileSync(path.join(dir, "atlas_svr_shadow_status.json"), "utf8"));
const rows = fs.readFileSync(path.join(dir, "atlas_svr_shadow.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
console.log(`RESULT ${JSON.stringify({ processFaults: status.processFaults, auctions: rows.filter((r) => r.ev === "auction").map((r) => r.auctionId),
  badHead: status.refusals.BAD_HEAD ?? 0, internalErrors: status.internalErrors,
  listenersAfterStop: [process.listenerCount("unhandledRejection"), process.listenerCount("uncaughtException")] })}`);
fs.rmSync(dir, { recursive: true, force: true });
