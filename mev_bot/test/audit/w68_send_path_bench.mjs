// W68 audit micro-benchmark (offline): the CPU between "pre-send reads returned" and "the first byte of
// eth_sendRawTransaction leaves", segment by segment, plus the v3 fast provider's signed-bytes -> wire time against a
// stub endpoint. The key is random and lives only in this process; nothing is sent anywhere.
//   node mev_bot/test/audit/w68_send_path_bench.mjs
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { ethers } from "ethers";
import { loadArtifact } from "../../hyperevm_common.mjs";
import { Breaker } from "../../keeper_engine.mjs";
import { createFastBroadcastProvider, createTxJournal } from "../../v3/v3_fast_rpc.mjs";

const artifact = loadArtifact();
if (!artifact) throw new Error("missing mev_bot/artifacts/ApexAtomicFlashExecutor.json (npm run compile)");
const iface = new ethers.Interface(artifact.abi);
const wallet = ethers.Wallet.createRandom();
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "apex-audit-"));
const A = (n) => ethers.getAddress(`0x${n.toString(16).padStart(40, "0")}`);
const step = (i) => ({ kind: 1, target: A(100 + i), tokenIn: A(200 + i), tokenOut: A(201 + i), zeroForOne: i % 2 === 0, sqrtPriceLimitX96: 0n, callData: "0x" });
const plan = { flashKind: 1, flashLender: A(1), aavePool: A(2), collateralAsset: A(3), debtAsset: A(4), borrower: A(5), debtToCover: 123_456_789_012n, minProfit: 1n, swapBackSteps: [step(0), step(1)] };
const overrides = { gasLimit: 900_000n, maxFeePerGas: 2_000_000_000n, maxPriorityFeePerGas: 500_000_000n, type: 2 };
const rows = [];
async function bench(name, n, fn) {
  for (let i = 0; i < Math.min(50, n); i++) await fn(i);
  const xs = [];
  for (let i = 0; i < n; i++) {
    const t = performance.now();
    const own = await fn(i);                             // a segment may time itself and return its own sample (ms)
    xs.push(typeof own === "number" ? own : performance.now() - t);
  }
  xs.sort((a, b) => a - b);
  rows.push({ segment: name, p50_ms: +xs[n >> 1].toFixed(3), p95_ms: +xs[Math.floor(n * 0.95)].toFixed(3) });
}
const withMin = (i) => ({ ...plan, minProfit: BigInt(i + 1) });
const contract = new ethers.Contract(A(9), artifact.abi, wallet);
const req = await contract.executeAaveLiquidation.populateTransaction(withMin(6), { ...overrides, nonce: 1, chainId: 999 });
const signed = await wallet.signTransaction(req);
await bench("encodeFunctionData (once per simulation, estimate and send)", 2000, (i) => void iface.encodeFunctionData("executeAaveLiquidation", [withMin(i)]));
await bench("sealed send: new ethers.Contract + populateTransaction", 300, (i) => new ethers.Contract(A(9), artifact.abi, wallet).executeAaveLiquidation.populateTransaction(withMin(i), { ...overrides, nonce: i, chainId: 999 }));
await bench("alternative: {to, data} from the cached Interface", 2000, (i) => ({ to: A(9), data: iface.encodeFunctionData("executeAaveLiquidation", [withMin(i)]), ...overrides, nonce: i, chainId: 999 }));
await bench("wallet.signTransaction", 300, (i) => wallet.signTransaction({ ...req, nonce: i }));
await bench("sealed send: Transaction.from(signed).hash", 1000, () => ethers.Transaction.from(signed).hash);
await bench("alternative: keccak256(signed)", 2000, () => ethers.keccak256(signed));
await bench("ONE read of Transaction.from(signed).from (sender recovery)", 300, () => void ethers.Transaction.from(signed).from);
const breaker = new Breaker({ maxConsecutiveReverts: 3, maxDailyGasWei: 10n ** 19n, haltFile: path.join(tmp, "HALT"), stateFile: path.join(tmp, "breaker_state.json"), globalHaltFile: path.join(tmp, "GLOBAL_HALT"), maxRollingRevertGasUsd: 75 });
breaker.record({ status: "EXECUTED_PROFIT_CAPTURED", gasWei: 1n });
await bench("sealed Breaker.canBroadcast() (3 per v2.5 send, synchronous disk reads)", 1000, () => breaker.canBroadcast());
// the v3 fast provider end to end: signed bytes in -> eth_sendRawTransaction handed to the (stub) endpoint
let sentAt = 0;
const endpoint = {
  url: "https://stub.invalid", redacted: "https://stub.invalid",
  call: async (method, params) => (method === "eth_sendRawTransaction" ? (sentAt = performance.now(), ethers.keccak256(params[0])) : null),
  batch: async (reqs) => reqs.map(() => ({ ok: true, result: null })),
};
await bench("v3 fast provider: signed bytes -> wire (journal write included)", 300, async (i) => {
  const journal = createTxJournal(path.join(tmp, `pending_${i}.json`));
  const provider = createFastBroadcastProvider({ endpoints: [endpoint, endpoint], journal });
  const raw = await wallet.signTransaction({ ...req, nonce: 10_000 + i });
  const t = performance.now();
  await provider.broadcastTransaction(raw);
  return sentAt - t;
});
console.table(rows);
fs.rmSync(tmp, { recursive: true, force: true });
