#!/usr/bin/env node
/**
 * univ4_fluid_bot latency benchmark (offline). A mock JSON-RPC endpoint answers every read the discovery scan makes
 * after a fixed round-trip delay, so the numbers show how many round trips a cycle waits for one after another.
 *
 *   node univ4_fluid_bot/test/bench/latency_bench.mjs [rttMs=25]
 *
 * Fixture: 3 Fluid vaults, 2 UniV4 pools, 2 Fluid DEX pools, 2 flash sources (Morpho, Aave). Disarmed, no network.
 */
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { performance } from "node:perf_hooks";

import { functionSelector as sel, keccak256Hex } from "../../../keepers_evm/evm_live_signer.mjs";
import { abiDecode, abiEncode } from "../../../keepers_evm/executor_v3_encoder.mjs";
import { discoverFluidOpportunities } from "../../fluid_live_discovery.mjs";
import { MULTICALL3_ADDRESS, ZERO_ADDRESS, makeReadOnlyRpc, padAddress, padInt256, padUint256 } from "../../rpc_safety.mjs";
import { loadRunnerConfig, runScanOnce } from "../../univ4_fluid_runner.mjs";

const RTT = Number(process.argv[2] ?? 25);
const A = (n) => `0x${n.toString(16).padStart(40, "0")}`;
const words = (...w) => `0x${w.map((x) => (typeof x === "bigint" ? padInt256(x) : padAddress(x))).join("")}`;
const q96 = 1n << 96n;
const blockHash = `0x${"ab".repeat(32)}`;
const nowMs = 1_800_000_001_000;
const [resolver, view, manager, dexResolver, lender, aavePool, aToken] = [101, 102, 103, 104, 105, 106, 107].map(A);
const toks = [A(11), A(12)];
const v4Pools = [{ currency0: toks[0], currency1: toks[1], fee: 3000, tickSpacing: 60 }, { currency0: toks[0], currency1: toks[1], fee: 500, tickSpacing: 10 }];
const feeById = new Map(v4Pools.map((p) => [keccak256Hex(Buffer.from(
  padAddress(p.currency0) + padAddress(p.currency1) + padUint256(BigInt(p.fee)) + padInt256(BigInt(p.tickSpacing)) + padAddress(ZERO_ADDRESS), "hex")).slice(2), BigInt(p.fee)]));
const discovery = {
  chainId: 1, vaultResolver: resolver, vaults: [A(1), A(2), A(3)], poolManager: manager, stateView: view, v4Pools,
  dexReservesResolver: dexResolver, fluidPools: [A(21), A(22)],
  flashSources: [{ kind: "MORPHO", provider: lender, token: toks[0] }, { kind: "AAVE", provider: aavePool, token: toks[0], balanceHolder: aToken }],
  gasUnits: "400000", tokenWei: { [toks[0]]: { numerator: "1000000000000", denominator: "1" } },
};

function answer(target, data) {
  const s = data.slice(0, 10);
  const arg = data.slice(10, 74);
  if (s === sel("getVaultLiquidation(address,uint256)")) {
    const debt = BigInt(`0x${data.slice(-64)}`) || 10_000n;
    return words(`0x${arg.slice(24)}`, toks[0], toks[1], ZERO_ADDRESS, ZERO_ADDRESS, debt, debt * 2n, 0n, 0n, 0n);
  }
  if (s === sel("getVaultState(address)")) return words(2n, -15n, 3n, 3n, 10_000n, 50_000n, 0n, -40n, 0n, 0n, 0n, 0n, 0n);
  if (s === sel("getVaultVariables2Raw(address)")) return words(500n << 72n);
  if (s === sel("getSlot0(bytes32)")) return words(q96 + q96 / 1000n, 19n, 0n, feeById.get(arg));
  if (s === sel("poolManager()")) return words(manager);
  if (s === sel("getLiquidity(bytes32)")) return words(10n ** 15n);
  if (s === sel("getTickBitmap(bytes32,int16)")) return words((1n << 3n) | (1n << 77n) | (1n << 200n));
  if (s === sel("getTickInfo(bytes32,int24)")) return words(10n ** 14n, 10n ** 13n, 0n, 0n);
  if (s === sel("getPoolReservesAdjusted(address)")) return words(`0x${arg.slice(24)}`, toks[0], toks[1], 1000n, 10n ** 27n, 10n ** 15n, 10n ** 15n, 10n ** 15n, 12n * 10n ** 14n, ...Array(22).fill(0n));
  if (s === sel("estimateSwapIn(address,bool,uint256,uint256)")) return words(BigInt(`0x${data.slice(-128, -64)}`) * 2n);
  if (s === sel("decimals()")) return words(12n);
  if (s === sel("balanceOf(address)")) return words(500_000n);
  if (s === sel("FLASHLOAN_PREMIUM_TOTAL()")) return words(5n);
  if (s === sel("getConfiguration(address)")) return words((1n << 56n) | (1n << 63n));
  if (s === sel("getReserveData(address)")) return words(...Array(8).fill(0n), aToken, ...Array(6).fill(0n));
  throw new Error(`bench fixture has no answer for ${target} ${s}`);
}

/** Mock endpoint: answers are memoised by request body so the timed region measures the bot, not the fixture. */
function mockFetch({ rtt = RTT, deadHosts = [] } = {}) {
  const stats = { requests: 0, inflight: 0, peak: 0 };
  const memo = new Map();
  const respond = (q) => {
    if (q.method === "eth_chainId") return "0x1";
    if (q.method === "eth_getBlockByNumber") return { number: "0x10", hash: blockHash, timestamp: "0x6b49d200", baseFeePerGas: "0x3b9aca00", gasLimit: "0x1c9c380" };
    const { to, data } = q.params[0];
    if (to.toLowerCase() !== MULTICALL3_ADDRESS.toLowerCase()) return answer(to.toLowerCase(), data);
    if (!memo.has(data)) {
      const [calls] = abiDecode(["(address,bool,bytes)[]"], `0x${data.slice(10)}`);
      memo.set(data, abiEncode(["(bool,bytes)[]"], [calls.map(([t, , cd]) => [true, answer(t.toLowerCase(), cd)])]));
    }
    return memo.get(data);
  };
  const fetchImpl = async (url, init) => {
    if (deadHosts.some((h) => String(url).includes(h))) throw new Error("connect ECONNREFUSED");
    stats.requests += 1;
    stats.inflight += 1;
    stats.peak = Math.max(stats.peak, stats.inflight);
    await new Promise((resolve) => setTimeout(resolve, rtt));
    stats.inflight -= 1;
    const req = JSON.parse(init.body);
    const body = JSON.stringify({ jsonrpc: "2.0", id: req.id, result: respond(req) });
    return { status: 200, text: async () => body };
  };
  return { fetchImpl, stats };
}

const median = (xs) => [...xs].sort((a, b) => a - b)[Math.floor(xs.length / 2)];
async function timed(fn, runs) {
  const xs = [];
  for (let i = 0; i < runs; i++) {
    const t = performance.now();
    await fn();
    xs.push(performance.now() - t);
  }
  return xs;
}

const report = { rttMs: RTT };
{
  const { fetchImpl, stats } = mockFetch();
  const rpc = makeReadOnlyRpc("https://rpc.good.invalid", { fetchImpl });
  const scan = await discoverFluidOpportunities({ rpc, config: discovery, nowMs }); // warm-up fills the fixture memo
  if (scan.failures.length) throw new Error(`bench fixture is broken: ${scan.failures.join(",")}`);
  const requests = stats.requests;
  stats.peak = 0;
  report.discoveryScanMs = Number(median(await timed(() => discoverFluidOpportunities({ rpc, config: discovery, nowMs }), 9)).toFixed(1));
  report.discoveryHttpRequests = requests;
  report.discoveryPeakConcurrentRequests = stats.peak;
  // rtt 0 still pays one timer tick per sequential request (about 15 ms on Windows), so this is not pure CPU
  const noDelay = mockFetch({ rtt: 0 });
  const rpc0 = makeReadOnlyRpc("https://rpc.good.invalid", { fetchImpl: noDelay.fetchImpl });
  await discoverFluidOpportunities({ rpc: rpc0, config: discovery, nowMs });
  report.discoveryScanRtt0Ms = Number(median(await timed(() => discoverFluidOpportunities({ rpc: rpc0, config: discovery, nowMs }), 15)).toFixed(1));
}

const realFetch = globalThis.fetch;
for (const [label, deadHosts] of [["cycleHealthyPrimaryMs", []], ["cycleDeadPrimaryMs", ["rpc.dead.invalid"]]]) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "u4bench-"));
  try {
    globalThis.fetch = mockFetch({ deadHosts }).fetchImpl;
    const env = {
      UNIV4_FLUID_LIVE_ARMED: "0", UNIV4_FLUID_DISCOVERY_JSON: JSON.stringify(discovery), UNIV4_FLUID_STATE_DIR: dir,
      UNIV4_FLUID_RPC_URLS: "https://rpc.dead.invalid,https://rpc.good.invalid",
    };
    const cfg = loadRunnerConfig(env); // one config for the whole run, as in main()
    report[label] = (await timed(() => runScanOnce({ env, config: cfg, now: () => nowMs }), 4)).map((ms) => Math.round(ms));
  } finally {
    globalThis.fetch = realFetch;
    fs.rmSync(dir, { recursive: true, force: true });
  }
}
process.stdout.write(`${JSON.stringify(report)}\n`);
