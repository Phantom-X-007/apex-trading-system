/**
 * OEV P2 evaluator latency: evaluate + simulate p50 / p99 for 1 / 10 / 50 affected borrowers. Not a test (node --test
 * does not pick it up). Prints one JSON line per case.
 *   node keepers_evm/test/bench/oev_eval_latency_bench.mjs [runs]
 *       mocks (oev_eval_fixture): every RPC answer delayed 20-30 ms (deterministic LCG jitter), 2 providers
 *   node keepers_evm/test/bench/oev_eval_latency_bench.mjs --live <rpcA,rpcB[,...]> [runs] [lookbackBlocks]
 *       READ-ONLY Ethereum mainnet probe (eth_call / eth_getStorageAt / eth_getLogs / eth_estimateGas only; no key, no
 *       send): the Aave v3 borrowers of the last `lookbackBlocks` Borrow logs, the N with the lowest health factor, and a
 *       synthetic ETH/USD SVR report 15% under the Aave view (observed 1 s after the pin), simulated with the state
 *       override on every provider; plus the already-on-chain refusal for the round Aave reads now. No executor is
 *       configured, so the executor simulation is not part of the live number (it is in the mock number).
 */
import { AAVE_V3_BORROW_TOPIC0, AAVE_V3_DEPLOYMENTS, GET_USER_ACCOUNT_DATA_FN } from "../../aave_v3_borrower_scan.mjs";
import { keeperCascadeSettings } from "../../keeper_runner.mjs";
import * as O from "../../oev_opportunity_eval.mjs";
import { makeFailoverRpc, openScanQuorum, toQuantity } from "../../../evm_hidden_edges_bot/rpc_and_safety.mjs";
import { D1, E6, ETH_AGG, EXEC, SP, USDC, WAD, WETH, addr, forwardOf, oevChain, oevNode, quorumOf, trigger } from "../unit/oev_eval_fixture.mjs";

/** The evaluator takes the exact report calldata; the bench synthesises it for its synthetic trigger (fixture encoder). */
const withReport = (t) => ({ trigger: t, forwardData: forwardOf(t) });

const live = process.argv[2] === "--live";
const args = live ? process.argv.slice(4) : process.argv.slice(2);
const runs = Math.max(3, Number(args[0]) || (live ? 5 : 25));
const settings = keeperCascadeSettings({});
const pct = (xs, p) => [...xs].sort((a, b) => a - b)[Math.min(xs.length - 1, Math.floor((p / 100) * xs.length))];
const row = (o) => console.log(JSON.stringify(o, (_k, v) => (typeof v === "bigint" ? v.toString() : typeof v === "number" ? Math.round(v * 10) / 10 : v)));

if (!live) {
  let seed = 7;
  const jitter = () => { seed = (seed * 1_103_515_245 + 12_345) % 2 ** 31; return 20 + (seed % 11); };
  for (const n of [1, 10, 50]) {
    const users = Object.fromEntries(Array.from({ length: n }, (_, i) => [addr(0xc000 + i), { coll: { [WETH]: 10n * WAD }, debt: { [USDC]: (24_000n + BigInt(i)) * E6 } }]));
    const st = oevChain({ users });
    st.profit = Object.fromEntries(Object.keys(users).map((b, i) => [b, (300n - BigInt(i)) * E6]));
    const ev = O.createOevOpportunityEvaluator({ executors: new Map([[1, EXEC]]), settings });
    const ms = [];
    let last;
    for (let k = 0; k < runs; k++) {
      const q = await quorumOf([oevNode(st, {}, { delayMs: jitter }), oevNode(st, {}, { delayMs: jitter })]);
      last = await ev({ ...withReport(trigger(2_850n * 10n ** 8n)), quorum: q, deployment: D1, borrowers: Object.keys(users) });
      if (last.status !== "OK") throw new Error(last.status);
      if (k > 0) ms.push(last.timing); // run 0 also loads the reserve catalog (2 rounds, once per process)
    }
    row({ mode: "mock", rpcMs: "20-30", affected: n, options: last.options.length, runs: ms.length, p50: pct(ms.map((t) => t.totalMs), 50), p99: pct(ms.map((t) => t.totalMs), 99),
      p50Read: pct(ms.map((t) => t.readMs), 50), p50Override: pct(ms.map((t) => t.overrideMs), 50), p50QuoteSim: pct(ms.map((t) => t.quoteSimMs), 50), p50Batch: pct(ms.map((t) => t.batchMs), 50) });
  }
} else {
  const urls = String(process.argv[3] ?? "").split(",").filter(Boolean);
  const rpc = makeFailoverRpc(urls, { expectChainId: 1, timeoutMs: 20_000 });
  const D = AAVE_V3_DEPLOYMENTS[1];
  const lookback = BigInt(Number(args[1]) || 10_000);
  const head = BigInt(await rpc.call("eth_blockNumber"));
  const seen = new Set();
  for (let from = head - lookback; from <= head; from += 5_000n) {
    const to = from + 4_999n > head ? head : from + 4_999n;
    for (const l of await rpc.call("eth_getLogs", [{ address: D.pool, topics: [AAVE_V3_BORROW_TOPIC0], fromBlock: toQuantity(from), toBlock: toQuantity(to) }])) seen.add(`0x${l.topics[2].slice(26)}`);
  }
  const q0 = await openScanQuorum(rpc, { chainId: 1, nowMs: Date.now(), maxHeadLagS: 60, concurrency: 64 });
  const all = [...seen];
  const rows = await q0.callMany(all.map((b) => ({ target: D.pool, fn: GET_USER_ACCOUNT_DATA_FN, args: [b] })));
  const ranked = all.map((b, i) => [b, rows[i]]).filter(([, r]) => r.ok && r.value[1] > 0n).sort((a, b) => (a[1].value[5] < b[1].value[5] ? -1 : 1)).map(([b]) => b);
  row({ mode: "live", providers: q0.providers, borrowersFromLogs: all.length, withDebt: ranked.length, lookbackBlocks: lookback });
  const ev = O.createOevOpportunityEvaluator({ settings });
  for (const n of [1, 10, 50]) {
    const ms = [];
    let last;
    for (let k = 0; k <= runs; k++) {
      const q = await openScanQuorum(rpc, { chainId: 1, nowMs: Date.now(), maxHeadLagS: 60, concurrency: 64 });
      const [aave] = await q.callMany([{ target: SP, fn: O.FN.roundData }]);
      const at = { stateBlock: Number(q.head.number), blockTarget: { block: Number(q.head.number) + 1, maxBlock: Number(q.head.number) + 4 } };
      last = await ev({ ...withReport(trigger((aave.value[1] * 85n) / 100n, { ...at, observationsTimestamp: Number(q.head.timestampS + 1n) })), quorum: q, deployment: D, borrowers: ranked.slice(0, n) });
      if (k > 0) ms.push(last.timing); // run 0 loads the catalog
      if (k === runs) {
        const dup = await ev({ ...withReport(trigger(aave.value[1], { ...at, observationsTimestamp: Number(aave.value[2]) })), quorum: q, deployment: D, borrowers: ranked.slice(0, n) });
        row({ mode: "live", case: "already-on-chain", aggregator: ETH_AGG, status: dup.status, ms: dup.timing.totalMs });
      }
    }
    const liq = last.borrowers.filter((b) => /^(BECOMES_)?LIQUIDATABLE$/.test(b.status)).length;
    row({ mode: "live", affected: n, status: last.status, modelled: last.affected?.modelled, liquidatableAfter: liq, changedReserves: last.affected?.changedReserves?.length,
      runs: ms.length, p50: pct(ms.map((t) => t.totalMs ?? 0), 50), p99: pct(ms.map((t) => t.totalMs ?? 0), 99), p50Read: pct(ms.map((t) => t.readMs ?? 0), 50), p50Override: pct(ms.map((t) => t.overrideMs ?? 0), 50) });
  }
}
