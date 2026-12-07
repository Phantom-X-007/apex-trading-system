/**
 * W68 scan price trust: latency of the armed path before / after the canonical-block proof, with mock RPCs answering
 * in 20-30 ms (deterministic LCG jitter). Not a test (node --test does not pick it up); run:
 *   node keepers_evm/test/bench/scan_price_trust_latency_bench.mjs [path/to/keeper_runner.mjs] [gateRuns] [executeRuns]
 * Point it at a base checkout's keeper_runner.mjs for the "before" numbers (a base module without
 * readCanonicalBlockHashes simply skips the proof). Prints one JSON line.
 *   gate:    signerHeadGate on one PegKeeper-shaped plan, 2 signer providers (head batch || block-hash reads ||
 *            eth_chainId per provider: review round 2 F4, same round)
 *   execute: openKeeperLive(...).execute over the in-memory chain (live_harness) behind the same latency, one
 *            PegKeeper plan per cycle, mined between cycles: gate + reconcile + simulate + sign + submit
 */
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

import { WAD, padUint256 } from "../../evm_rpc.mjs";
import * as S from "../../evm_live_signer.mjs";
import { RPC_URL, RPC_URL_B, aggregate3WordsReturn, armedEnv, createMockEvm, headHashOf, writeKeyFile } from "../unit/live_harness.mjs";
import { pegKeeperRow } from "../unit/pegkeeper_membership_fixture.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const runnerPath = path.resolve(process.argv[2] ?? path.join(HERE, "..", "..", "keeper_runner.mjs"));
const GATE_RUNS = Number(process.argv[3] ?? 400);
const EXEC_RUNS = Number(process.argv[4] ?? 80);
const KR = await import(pathToFileURL(runnerPath).href);

let seed = 0x5eed;
const jitterMs = () => {
  seed = (seed * 1_103_515_245 + 12_345) % 2_147_483_648;
  return 20 + (seed % 11); // 20..30 ms
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const pct = (xs, p) => {
  const s = [...xs].sort((a, b) => a - b);
  return Math.round(s[Math.min(s.length - 1, Math.floor((p / 100) * s.length))] * 10) / 10;
};
const now = () => Number(process.hrtime.bigint()) / 1e6;

// ---- gate only ------------------------------------------------------------------------------------------------------
const HEAD = 20_000_000n;
const probe = (provider) => ({
  provider,
  call: async (method, params) => {
    await sleep(jitterMs());
    if (method === "eth_call") return aggregate3WordsReturn([1n, HEAD, 0xabcdefn]);
    if (method === "eth_chainId") return "0x1";
    if (method === "eth_getBlockByNumber") return { number: params[0], hash: headHashOf(BigInt(params[0])) };
    throw new Error(method);
  },
});
const probes = [probe("a.example"), probe("b.example")];
const plan = { id: "curve_pegkeeper_v2:pk", source: "curve_pegkeeper_v2", chainId: 1, pricedAtBlock: HEAD, pricedAtBlockHash: headHashOf(HEAD) };
const hasProof = typeof KR.readCanonicalBlockHashes === "function";
const gateMs = [];
let gateForwarded = 0;
for (let i = 0; i < GATE_RUNS; i++) {
  const t = now();
  const g = await KR.signerHeadGate({
    plans: [plan], scanHeads: new Map([[1, HEAD]]), readHead: (cid) => KR.readMaxSignerHead(probes, cid),
    ...(hasProof ? { readBlockHashes: (cid, nums) => KR.readCanonicalBlockHashes(probes, nums, { chainId: cid }), extraBlocks: [{ chainId: 1, number: HEAD, hash: headHashOf(HEAD) }] } : {}),
  });
  gateMs.push(now() - t);
  gateForwarded += g.forward.length;
}

// ---- full armed execute -----------------------------------------------------------------------------------------------
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "apex-spt-bench-"));
const POOL = "0x9999999999999999999999999999999999999991";
const mock = createMockEvm({ onCall: ({ to }) => (to === POOL ? { result: `0x${padUint256(50n * WAD)}` } : null) });
let requests = 0;
const fetchImpl = async (url, init) => {
  requests += 1;
  await sleep(jitterMs());
  return mock.fetchImpl(url, init);
};
const execMs = [];
let broadcast = 0;
try {
  const env = armedEnv("KEEPER", { keyFile: writeKeyFile(dir), extra: { KEEPER_STATE_DIR: path.join(dir, "state"), KEEPER_LIVE_RPC_URLS_1: `${RPC_URL},${RPC_URL_B}`, KEEPER_PEGKEEPER_POOLS_JSON: JSON.stringify([pegKeeperRow(POOL)]) } });
  const config = KR.loadRunnerConfig({ ...env, KEEPER_LIVE_ARMED: "0" });
  const breaker = { check: () => ({ ok: true, halted: false }), recordRevert: () => {}, recordSuccess: () => {} };
  const live = await KR.openKeeperLive({ env, config, armedConfig: S.resolveLiveArming(env, KR.keeperDynamicBidSpec(env)).config, breaker, deps: { live: { fetchImpl, lockDir: path.join(dir, "locks"), haltFiles: [] } } });
  const opp = { keeper: "curve_pegkeeper_v2", poolId: "pk", poolAddress: POOL, action: "SIMULATED_READY", executable: true, rewardDecimals: 18, rewardTokenPriceUsdWad: WAD, estimatedCallerProfitRaw: (50n * WAD).toString(), grossRewardUsdWad: 50n * WAD };
  try {
    for (let i = 0; i < EXEC_RUNS; i++) {
      const h = mock.state.headNumber;
      const t = now();
      const out = await live.execute({ scanHeads: new Map([[1, h]]), keepers: { curve_pegkeeper_v2: { opportunities: [opp] } }, ethPriceUsdWad: 3_000n * WAD, ethPriceAt: { number: h, hash: headHashOf(h) } });
      execMs.push(now() - t);
      broadcast += out.broadcast;
      const sent = mock.bundleTxs().at(-1);
      if (out.broadcast && sent) mock.mine(S.parseSignedEip1559(sent).hash, 1);
      mock.state.headNumber += 1n;
    }
  } finally {
    live.close();
  }
} finally {
  fs.rmSync(dir, { recursive: true, force: true });
}

console.log(JSON.stringify({
  runner: path.relative(process.cwd(), runnerPath) || runnerPath,
  canonicalProof: hasProof,
  rpcLatencyMs: "20-30",
  gate: { runs: GATE_RUNS, forwarded: gateForwarded, p50: pct(gateMs, 50), p99: pct(gateMs, 99) },
  execute: { runs: EXEC_RUNS, broadcast, requestsPerCycle: Math.round((requests / Math.max(1, EXEC_RUNS)) * 10) / 10, p50: pct(execMs, 50), p99: pct(execMs, 99) },
}));
