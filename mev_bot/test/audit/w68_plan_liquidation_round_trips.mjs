// W68 audit measurement (offline, fake RPC with a fixed delay): the sequential round trips inside the sealed
// keeper_engine.planLiquidation on a cold liquidation (no pre-warmed template): the Multicall3 read, then a SEPARATE
// batch for Morpho's balanceOf(debt asset) that could ride in the same Multicall3.
//   node mev_bot/test/audit/w68_plan_liquidation_round_trips.mjs [rttMs=5]
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { ethers } from "ethers";
import { loadArtifact } from "../../hyperevm_common.mjs";
import { createKeeper, loadConfig } from "../../keeper_engine.mjs";

const RTT = Number(process.argv[2] ?? 5);
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "apex-audit-"));
const coder = ethers.AbiCoder.defaultAbiCoder();
const MC3 = new ethers.Interface(["function aggregate3((address target,bool allowFailure,bytes callData)[] calls) returns ((bool success,bytes returnData)[])"]);
const word = (n) => coder.encode(["uint256"], [n]);
const RESERVE_DATA = coder.encode(["uint256", "uint256", "uint256", "uint256", "uint256", "uint256", "uint256", "uint40", "bool"], [10n ** 20n, 0n, 5n * 10n ** 9n, 0n, 0n, 0n, 0n, 0, true]);
const answer = (data) => (data.startsWith("0x28dd2d01") ? RESERVE_DATA : word(10n ** 8n));   // getUserReserveData, else a price / balance
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const log = [];
let t0 = performance.now();
const stamp = (kind, method, start) => log.push(`${kind} ${method} @${start.toFixed(1)}->${(performance.now() - t0).toFixed(1)}ms`);
const rpc = {
  async call(method, params) {
    const start = performance.now() - t0;
    await wait(RTT);
    stamp("call", method, start);
    if (method === "eth_getCode") return "0x6001";
    if (method === "eth_call" && params[0].data.startsWith(MC3.getFunction("aggregate3").selector)) {
      const [calls] = MC3.decodeFunctionData("aggregate3", params[0].data);
      return MC3.encodeFunctionResult("aggregate3", [calls.map((c) => [true, answer(c.callData)])]);
    }
    return word(1n);
  },
  async batch(reqs) {
    const start = performance.now() - t0;
    await wait(RTT);
    stamp(`batch(${reqs.length})`, reqs[0][0], start);
    return reqs.map((r) => ({ ok: true, result: answer(r[1][0].data) }));
  },
};
const artifact = loadArtifact();
if (!artifact) throw new Error("missing mev_bot/artifacts/ApexAtomicFlashExecutor.json (npm run compile)");
const keeper = createKeeper({
  rpc, config: loadConfig({}), artifact, mids: async () => ({ HYPE: 40 }), stateDir: tmp, log: () => {},
  borrowerCachePath: path.join(tmp, "b.json"), morphoCachePath: path.join(tmp, "m.json"), globalHaltFile: path.join(tmp, "GLOBAL_HALT"),
});
const A = (n) => ethers.getAddress(`0x${n.toString(16).padStart(40, "0")}`);
Object.assign(keeper.state, { dataProvider: A(1), oracle: A(2), reserves: [A(3), A(4), A(5)] });
for (const r of keeper.state.reserves) keeper.state.decimals.set(r.toLowerCase(), 18);
const target = { user: A(9), healthFactor: 9n * 10n ** 17n };
await keeper.planLiquidation(target);                    // warm-up: the one-time Multicall3 code probe
log.length = 0;
t0 = performance.now();
const plan = await keeper.planLiquidation(target);
console.log(JSON.stringify({ fakeRttMs: RTT, planLiquidationMs: +(performance.now() - t0).toFixed(1), sequentialRoundTrips: log, reason: plan.reason }, null, 2));
fs.rmSync(tmp, { recursive: true, force: true });
