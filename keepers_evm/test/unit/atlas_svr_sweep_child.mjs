// OEV P6 round 5: runs ONE row of the external-input sweep (atlas_svr_sweep_cases.mjs) in its own process. The parent
// test starts it with `node --unhandled-rejections=strict` and requires exit code 0 with both markers: an uncaught
// exception or an unhandled rejection anywhere (socket handler, timer, callback, file I/O) ends the process with 1 before
// "STOPPED" is printed. Usage: node --unhandled-rejections=strict atlas_svr_sweep_child.mjs "<row name>"
import { rowByName, tick } from "./atlas_svr_sweep_cases.mjs";

const r = rowByName(process.argv[2]);
if (!r) { console.error(`unknown row ${process.argv[2]}`); process.exit(3); }
const obs = await r.run();
await tick(30); // late rejections and timers surface while the client is still running
console.log("BEFORE_STOP");
obs.stop();
await tick(30); // and after stop(): grace timers, close events
console.log("STOPPED");
